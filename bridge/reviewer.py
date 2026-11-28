"""Reviewers for one closed trade.

ClaudeReviewer asks Claude through the Anthropic SDK and gets the review back as JSON constrained
to REVIEW_SCHEMA (structured outputs), so there is nothing to scrape out of free text.
RuleReviewer needs no API key: it checks the trade against a few fixed rules. The bridge, the panel
and the dashboard run on it out of the box, and it answers when Claude cannot be reached.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Literal

import anthropic
from pydantic import BaseModel, ValidationError

from .events import ClosedTrade


class TradeReview(BaseModel):
    verdict: Literal["good", "acceptable", "poor"]
    summary: str
    went_right: list[str]
    went_wrong: list[str]
    missed_setup: str
    rule_flags: list[str]
    confidence: Literal["low", "medium", "high"]


REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["good", "acceptable", "poor"]},
        "summary": {"type": "string"},
        "went_right": {"type": "array", "items": {"type": "string"}},
        "went_wrong": {"type": "array", "items": {"type": "string"}},
        "missed_setup": {"type": "string"},
        "rule_flags": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["verdict", "summary", "went_right", "went_wrong", "missed_setup", "rule_flags", "confidence"],
    "additionalProperties": False,
}

SYSTEM = """You review one closed MetaTrader 5 trade for a trader's audit log.
Judge the process, not the result: a loss that respected the stop and the plan can be good, a winner
taken without a stop is poor. Use only the facts given. When something you would need is missing
(bars around the trade, the trader's written rules), say so in missed_setup and lower your confidence.
sl and tp are the levels the position opened with; sl_close and tp_close are the levels at the close,
which differ when the trader moved them. r_multiple is measured against the opening stop.
summary: one sentence under 160 characters, plain words, no markdown.
rule_flags: short snake_case labels such as no_stop_loss, widened_stop, loss_beyond_stop, early_exit, oversized, chased_entry."""

# The SDK already retries these with backoff (max_retries); what still fails after that is retried
# again by the bridge, a few times, before it falls back to the rule reviewer.
RETRYABLE = (anthropic.RateLimitError, anthropic.InternalServerError, anthropic.APIConnectionError)

SERVER_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ReviewError(RuntimeError):
    """Claude answered, but not with a usable review."""


class ReviewRefused(ReviewError):
    """Claude declined the request (stop_reason "refusal")."""


class RateLimiter:
    """Token bucket: at most `per_minute` requests in any minute, in bursts of up to that many.

    acquire() waits with asyncio.sleep, so a full bucket delays the next review but never blocks the
    bridge's event loop, and never anything inside MetaTrader.
    """

    def __init__(self, per_minute: int, clock=time.monotonic, sleep=asyncio.sleep):
        if per_minute < 1:
            raise ValueError("per_minute must be at least 1")
        self.capacity = float(per_minute)
        self.rate = per_minute / 60.0
        self.tokens = float(per_minute)
        self.clock = clock
        self.sleep = sleep
        self.updated = clock()
        self._lock = asyncio.Lock()

    async def acquire(self) -> float:
        """Take one request slot; returns the seconds spent waiting for it."""
        waited = 0.0
        async with self._lock:
            while True:
                now = self.clock()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return waited
                delay = (1 - self.tokens) / self.rate
                await self.sleep(delay)
                waited += delay


class RuleReviewer:
    """A fixed checklist. It knows nothing about the chart, so its confidence is always low."""

    name = "rules"

    async def review(self, trade: ClosedTrade, context: dict | None = None) -> dict:
        r = trade.r_multiple
        right: list[str] = []
        wrong: list[str] = []
        flags: list[str] = []
        if trade.sl:
            right.append("had a stop loss")
        else:
            wrong.append("no stop loss on the position")
            flags.append("no_stop_loss")
        if trade.sl and trade.sl_close and abs(trade.sl_close - trade.sl) > 1e-9:
            tighter = trade.sl_close > trade.sl if trade.side == "buy" else trade.sl_close < trade.sl
            if tighter:
                right.append("moved the stop in the trade's favour")
            else:
                wrong.append("widened the stop after entry")
                flags.append("widened_stop")
        if trade.reason == "tp":
            right.append("closed at the take profit")
        if trade.reason == "so":
            wrong.append("closed by a margin stop out")
            flags.append("stop_out")
        if r is not None:
            if r <= -1.1:
                wrong.append(f"lost {abs(r):.2f}R, more than the planned 1R")
                flags.append("loss_beyond_stop")
            elif r < 0:
                right.append(f"loss kept to {abs(r):.2f}R")
            elif r < 0.5 and trade.reason in ("client", "expert", "mobile", "web"):
                wrong.append(f"closed by hand at {r:+.2f}R, before the target")
                flags.append("early_exit")
        costs = abs(trade.commission) + abs(min(trade.swap, 0.0))
        if trade.profit > 0 and costs > 0.25 * trade.profit:
            wrong.append("costs took over a quarter of the gross profit")
            flags.append("high_costs")

        if {"no_stop_loss", "widened_stop", "stop_out", "loss_beyond_stop"} & set(flags):
            verdict = "poor"
        elif trade.reason == "tp" or (r is not None and r >= 1):
            verdict = "good"
        else:
            verdict = "acceptable"
        r_text = f"{r:+.2f}R" if r is not None else "no stop, so no R"
        summary = (f"{trade.side.title()} {trade.symbol} {trade.volume:g} lots: net {trade.net:+.2f}, "
                   f"{r_text}, closed by {trade.reason}.")
        return TradeReview(
            verdict=verdict, summary=summary, went_right=right, went_wrong=wrong,
            missed_setup="Not checked: the rule reviewer has no chart data.",
            rule_flags=flags, confidence="low",
        ).model_dump()


class ClaudeReviewer:
    """Reviews a trade with Claude. One request per trade, JSON out, rate-limited."""

    def __init__(self, client: anthropic.AsyncAnthropic | None = None, model: str = "claude-opus-5-5",
                 effort: str = "medium", limiter: RateLimiter | None = None, server_fallback: bool = True,
                 rules: str = ""):
        # max_retries: the SDK's own backoff for 408/409/429/5xx and dropped connections.
        self.client = client or anthropic.AsyncAnthropic(max_retries=3)
        self.model = model
        self.name = model
        self.effort = effort
        self.limiter = limiter or RateLimiter(20)
        self.server_fallback = server_fallback
        self.rules = rules.strip()

    def prompt(self, trade: ClosedTrade, context: dict | None = None) -> str:
        parts = ["Closed trade:", json.dumps(trade.facts(), indent=1)]
        bars = (context or {}).get("bars")
        if bars:
            parts += ["M15 bars from 2 hours before entry to the close (time, open, high, low, close):",
                      json.dumps(bars)]
        else:
            parts.append("No bars were sent with this trade.")
        if self.rules:
            parts += ["The trader's written rules:", self.rules]
        else:
            parts.append("The trader's written rules were not provided.")
        return "\n".join(parts)

    async def review(self, trade: ClosedTrade, context: dict | None = None) -> dict:
        await self.limiter.acquire()
        request = {
            "model": self.model,
            "max_tokens": 16000,
            "system": SYSTEM,
            "messages": [{"role": "user", "content": self.prompt(trade, context)}],
            "output_config": {
                "effort": self.effort,
                "format": {"type": "json_schema", "schema": REVIEW_SCHEMA},
            },
        }
        if self.server_fallback:
            # If the model declines, the API reruns the same request on a fallback model in the
            # same call. This SDK release has no `fallbacks` argument yet, hence extra_body.
            response = await self.client.beta.messages.create(
                betas=[SERVER_FALLBACK_BETA], extra_body={"fallbacks": "default"}, **request)
        else:
            response = await self.client.messages.create(**request)

        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            raise ReviewRefused(f"declined ({getattr(details, 'category', None) or 'no category'})")
        if response.stop_reason == "max_tokens":
            raise ReviewError("the review was cut off at max_tokens")
        text = next((block.text for block in response.content if block.type == "text"), "")
        try:
            return TradeReview.model_validate_json(text).model_dump()
        except ValidationError as exc:
            raise ReviewError(f"the review did not match the schema ({exc.error_count()} errors)") from None

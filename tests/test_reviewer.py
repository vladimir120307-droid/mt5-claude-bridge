import asyncio
import json
from types import SimpleNamespace

import pytest

from bridge.events import parse_event
from bridge.reviewer import (REVIEW_SCHEMA, SERVER_FALLBACK_BETA, ClaudeReviewer, RateLimiter, ReviewError,
                             ReviewRefused, RuleReviewer)

GOOD = {"verdict": "good", "summary": "Entry at the pullback, stop under the swing, target hit.",
        "went_right": ["respected the stop"], "went_wrong": [], "missed_setup": "", "rule_flags": [],
        "confidence": "medium"}


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s


def test_rate_limiter_spaces_requests_without_blocking():
    clock = FakeClock()
    limiter = RateLimiter(3, clock=clock, sleep=clock.sleep)

    async def take(n):
        return [await limiter.acquire() for _ in range(n)]

    waits = asyncio.run(take(5))
    assert waits[:3] == [0.0, 0.0, 0.0]            # a burst of three goes straight through
    assert waits[3] == pytest.approx(20.0)        # then one every 20 s (3 a minute)
    assert waits[4] == pytest.approx(20.0)
    assert clock.t == pytest.approx(40.0)


def review(trade_over, make_event):
    return asyncio.run(RuleReviewer().review(parse_event(make_event(**trade_over))))


def test_rules_target_hit_is_good(make_event):
    r = review({}, make_event)
    assert r["verdict"] == "good" and r["confidence"] == "low"
    assert "closed at the take profit" in r["went_right"]


def test_rules_no_stop_is_poor_even_when_it_won(make_event):
    r = review({"sl": 0, "reason": "client"}, make_event)
    assert r["verdict"] == "poor" and "no_stop_loss" in r["rule_flags"]


def test_rules_loss_past_the_stop_is_poor(make_event):
    r = review({"close_price": 2341.0, "profit": -90.0, "reason": "sl"}, make_event)   # -1.5R
    assert r["verdict"] == "poor" and "loss_beyond_stop" in r["rule_flags"]


def test_rules_clean_stop_out_is_acceptable(make_event):
    r = review({"close_price": 2344.0, "profit": -60.0, "reason": "sl"}, make_event)   # -1R exactly
    assert r["verdict"] == "acceptable" and r["rule_flags"] == []


def test_rules_early_manual_exit_is_flagged(make_event):
    r = review({"close_price": 2351.0, "profit": 10.0, "reason": "client"}, make_event)
    assert "early_exit" in r["rule_flags"]


class FakeMessages:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def fake_client(text=None, stop_reason="end_turn", category=None):
    content = [SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text or "")]
    response = SimpleNamespace(stop_reason=stop_reason, content=content,
                               stop_details=SimpleNamespace(category=category) if category else None)
    beta = FakeMessages(response)
    plain = FakeMessages(response)
    return SimpleNamespace(beta=SimpleNamespace(messages=beta), messages=plain), beta, plain


def claude(client, **kw):
    clock = FakeClock()
    return ClaudeReviewer(client=client, limiter=RateLimiter(60, clock=clock, sleep=clock.sleep), **kw)


def test_claude_request_uses_structured_output_and_fallback(make_event):
    client, beta, _ = fake_client(json.dumps(GOOD))
    reviewer = claude(client, rules="Risk 1% per trade. No trades in the first 15 minutes of New York.")
    out = asyncio.run(reviewer.review(parse_event(make_event())))
    assert out == GOOD
    call = beta.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["output_config"] == {"effort": "medium", "format": {"type": "json_schema", "schema": REVIEW_SCHEMA}}
    assert call["betas"] == [SERVER_FALLBACK_BETA] and call["extra_body"] == {"fallbacks": "default"}
    assert "thinking" not in call and "temperature" not in call
    prompt = call["messages"][0]["content"]
    assert '"r_multiple": 2.0' in prompt and "Risk 1% per trade" in prompt


def test_claude_without_server_fallback_uses_the_plain_endpoint(make_event):
    client, beta, plain = fake_client(json.dumps(GOOD))
    asyncio.run(claude(client, server_fallback=False).review(parse_event(make_event())))
    assert plain.calls and not beta.calls
    assert "betas" not in plain.calls[0]


def test_claude_refusal_and_bad_output_raise(make_event):
    trade = parse_event(make_event())
    client, _, _ = fake_client(stop_reason="refusal", category="cyber")
    with pytest.raises(ReviewRefused, match="cyber"):
        asyncio.run(claude(client).review(trade))
    client, _, _ = fake_client(json.dumps({**GOOD, "verdict": "great"}))
    with pytest.raises(ReviewError, match="schema"):
        asyncio.run(claude(client).review(trade))
    client, _, _ = fake_client(json.dumps(GOOD), stop_reason="max_tokens")
    with pytest.raises(ReviewError, match="max_tokens"):
        asyncio.run(claude(client).review(trade))


def test_rules_widened_stop_is_poor_and_a_trailed_stop_is_noted(make_event):
    widened = review({"close_price": 2341.0, "profit": -90.0, "reason": "sl", "sl_close": 2341.0}, make_event)
    assert widened["verdict"] == "poor" and "widened_stop" in widened["rule_flags"]
    trailed = review({"close_price": 2356.0, "profit": 60.0, "reason": "sl", "sl_close": 2356.0}, make_event)
    assert "moved the stop in the trade's favour" in trailed["went_right"]
    assert trailed["verdict"] == "good"                            # +1R against the opening stop

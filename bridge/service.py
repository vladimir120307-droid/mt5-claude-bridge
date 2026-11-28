"""The bridge: watch the inbox, review each closed trade, answer the EA, log everything.

MetaTrader never waits for anything here. The EA drops one small file in OnTradeTransaction and
returns; the review runs on this side, at the pace the rate limiter allows, and the answer is a file
that the panel picks up on its next timer tick. If this process is down, trades simply queue up in
the inbox and are reviewed when it starts again.

    python -m bridge.service                  # watch the MT5 shared folder until Ctrl+C
    python -m bridge.service --once           # review what is in the inbox now, then exit
    python -m bridge.service --root DIR --reviewer offline
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import random
import signal
import time

import anthropic

from .config import Settings
from .events import ClosedTrade, EventError, read_event, reply_for, write_json_atomic
from .reviewer import RETRYABLE, ClaudeReviewer, RateLimiter, ReviewError, RuleReviewer
from .store import Store

log = logging.getLogger("tradebridge")


class Bridge:
    def __init__(self, settings: Settings, reviewer, fallback=None, store: Store | None = None, sleep=asyncio.sleep):
        self.s = settings
        settings.ensure_dirs()
        self.reviewer = reviewer
        self.fallback = fallback or RuleReviewer()
        self.store = store or Store(settings.db_path)
        self.sleep = sleep
        self.queue: asyncio.Queue | None = None

    # ------------------------------------------------------------------ inbox
    def scan_inbox(self) -> list[ClosedTrade]:
        """New closed trades from the EA, oldest first. Every file read is moved to processed/."""
        new = []
        try:
            paths = sorted(self.s.inbox.glob("*.json"), key=lambda p: (p.stat().st_mtime, p.name))
        except FileNotFoundError:
            return new
        for path in paths:
            try:
                trade = read_event(path)
            except EventError as exc:
                log.warning("skipping %s: %s", path.name, exc)
                self._archive(path, prefix="bad-")
                continue
            except OSError:          # still locked by the terminal: next tick
                continue
            self._archive(path)
            if self.store.add_trade(trade):
                new.append(trade)
            else:
                log.info("deal %s is already logged, ignoring the repeat", trade.ticket)
        return new

    def _archive(self, path, prefix: str = "") -> None:
        with contextlib.suppress(OSError):
            os.replace(path, self.s.processed / (prefix + path.name))

    # ----------------------------------------------------------------- review
    async def review_one(self, trade: ClosedTrade) -> dict:
        """Review one trade and answer the panel. Retries what can be retried; if the reviewer still
        fails, the rule reviewer answers, so every closed trade gets a reply."""
        started = time.perf_counter()
        review, error = None, None
        name = getattr(self.reviewer, "name", "reviewer")
        for attempt in range(1, self.s.max_attempts + 1):
            try:
                review = await self.reviewer.review(trade)
                break
            except RETRYABLE as exc:
                error = f"{type(exc).__name__}: {exc}"
                if attempt == self.s.max_attempts:
                    break
                delay = min(60.0, 2.0 ** attempt + random.random())
                log.warning("deal %s: %s, retry %d in %.1f s", trade.ticket, type(exc).__name__, attempt, delay)
                await self.sleep(delay)
            except (ReviewError, anthropic.APIError) as exc:   # bad request, auth, refusal, schema: no retry
                error = f"{type(exc).__name__}: {exc}"
                break
        if review is None:
            log.warning("deal %s: %s; answering with the rule reviewer", trade.ticket, error)
            review = await self.fallback.review(trade)
            name = f"{self.fallback.name} (fallback)"
        latency_ms = int((time.perf_counter() - started) * 1000)
        write_json_atomic(self.s.outbox / f"{trade.ticket}.json", reply_for(trade, review, name, latency_ms))
        self.store.add_review(trade.ticket, review, name, latency_ms, error)
        log.info("deal %s %s %s: %s in %d ms (%s)", trade.ticket, trade.side, trade.symbol,
                 review["verdict"], latency_ms, name)
        return review

    # ------------------------------------------------------------------- loop
    async def run(self, stop: asyncio.Event | None = None) -> None:
        stop = stop or asyncio.Event()
        self.queue = asyncio.Queue()
        for trade in self.store.pending():           # reviews a restart interrupted
            self.queue.put_nowait(trade)
        workers = [asyncio.create_task(self._worker()) for _ in range(max(1, self.s.workers))]
        heartbeat = asyncio.create_task(self._heartbeat(stop))
        try:
            while not stop.is_set():
                for trade in self.scan_inbox():
                    await self.queue.put(trade)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), self.s.poll_ms / 1000)
        finally:
            for task in (*workers, heartbeat):
                task.cancel()
            await asyncio.gather(*workers, heartbeat, return_exceptions=True)
            self._write_status(online=False)

    async def run_once(self) -> list[dict]:
        """Review everything in the inbox and everything still pending, then return."""
        self.scan_inbox()
        return [await self.review_one(trade) for trade in self.store.pending()]

    async def _worker(self) -> None:
        while True:
            trade = await self.queue.get()
            try:
                await self.review_one(trade)
            except Exception:                         # one bad trade must not stop the worker
                log.exception("review of deal %s failed", trade.ticket)
            finally:
                self.queue.task_done()

    async def _heartbeat(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self._write_status(online=True)
            await asyncio.sleep(2)

    def _write_status(self, online: bool) -> None:
        with contextlib.suppress(OSError):
            write_json_atomic(self.s.status_file, {
                "v": 1, "online": online, "ts_ms": int(time.time() * 1000),
                "reviewer": getattr(self.reviewer, "name", "?"),
                "queue": self.queue.qsize() if self.queue else 0, "pid": os.getpid(),
            })


def make_reviewer(s: Settings):
    if s.reviewer == "claude":
        rules_file = s.root / "rules.md"        # the trader's own rules, sent with every review
        rules = rules_file.read_text(encoding="utf-8") if rules_file.exists() else ""
        return ClaudeReviewer(model=s.model, effort=s.effort, limiter=RateLimiter(s.requests_per_minute), rules=rules)
    return RuleReviewer()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Review closed MT5 trades and answer the panel.")
    ap.add_argument("--root", help="TradeBridge folder (default: MT5 Common\\Files\\TradeBridge)")
    ap.add_argument("--reviewer", choices=["claude", "offline"], help="default: claude when an API key is set")
    ap.add_argument("--once", action="store_true", help="review what is waiting, then exit")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    s = Settings.from_env(a.root, reviewer=a.reviewer)
    bridge = Bridge(s, make_reviewer(s))
    log.info("bridge on %s, reviewer %s", s.root, getattr(bridge.reviewer, "name", "?"))
    if a.once:
        asyncio.run(bridge.run_once())
        return 0

    stop = asyncio.Event()

    async def runner():
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, AttributeError, ValueError):
                loop.add_signal_handler(sig, stop.set)    # on Windows, Ctrl+C raises KeyboardInterrupt instead
        await bridge.run(stop)

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(runner())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

import asyncio
import json

import anthropic
import httpx

from bridge.config import Settings
from bridge.reviewer import RuleReviewer
from bridge.service import Bridge
from simulate_ea import make_event as sim_event, write_event


def settings(tmp_path, **kw):
    return Settings(root=tmp_path / "TradeBridge", poll_ms=20, **kw)


async def no_sleep(_):
    return None


def api_error(cls, status):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(f"status {status}", response=httpx.Response(status, request=request), body=None)


class FlakyReviewer:
    """Fails `failures` times with `error`, then reviews like the rule reviewer."""
    name = "claude-opus-5-5"

    def __init__(self, failures, error):
        self.failures, self.error, self.calls = failures, error, 0

    async def review(self, trade, context=None):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return await RuleReviewer().review(trade)


def test_inbox_to_outbox_with_duplicates_and_a_bad_file(tmp_path, make_event):
    s = settings(tmp_path)
    s.ensure_dirs()
    write_event(s.inbox, make_event(ticket=11))
    write_event(s.inbox, make_event(ticket=12, sl=0, reason="client"))
    (s.inbox / "13.json").write_text('{"v": 1, "ticket": 13}', encoding="utf-8")       # incomplete
    (s.inbox / "14.tmp").write_text("{", encoding="utf-8")                              # still being written
    bridge = Bridge(s, RuleReviewer())
    reviews = asyncio.run(bridge.run_once())
    assert [r["verdict"] for r in reviews] == ["good", "poor"]
    assert sorted(p.name for p in s.outbox.iterdir()) == ["11.json", "12.json"]
    assert sorted(p.name for p in s.processed.iterdir()) == ["11.json", "12.json", "bad-13.json"]
    assert [p.name for p in s.inbox.iterdir()] == ["14.tmp"]
    reply = json.loads((s.outbox / "12.json").read_text(encoding="utf-8"))
    assert reply["verdict"] == "poor" and reply["reviewer"] == "rules"

    write_event(s.inbox, make_event(ticket=11))           # the EA sends a deal twice
    assert asyncio.run(bridge.run_once()) == []
    stats = bridge.store.stats()
    assert stats["trades"] == 2 and stats["reviewed"] == 2 and stats["verdicts"]["poor"] == 1


def test_rate_limits_are_retried(tmp_path, make_event):
    s = settings(tmp_path)
    s.ensure_dirs()
    write_event(s.inbox, make_event(ticket=21))
    flaky = FlakyReviewer(2, api_error(anthropic.RateLimitError, 429))
    bridge = Bridge(s, flaky, sleep=no_sleep)
    asyncio.run(bridge.run_once())
    item = bridge.store.get(21)
    assert flaky.calls == 3
    assert item["reviewer"] == "claude-opus-5-5" and item["error"].startswith("RateLimitError")


def test_auth_error_falls_back_to_rules_at_once(tmp_path, make_event):
    s = settings(tmp_path)
    s.ensure_dirs()
    write_event(s.inbox, make_event(ticket=31))
    flaky = FlakyReviewer(99, api_error(anthropic.AuthenticationError, 401))
    bridge = Bridge(s, flaky, sleep=no_sleep)
    asyncio.run(bridge.run_once())
    item = bridge.store.get(31)
    assert flaky.calls == 1                                   # no point retrying a bad key
    assert item["reviewer"] == "rules (fallback)" and item["review"]["verdict"] == "good"
    reply = json.loads((s.outbox / "31.json").read_text(encoding="utf-8"))
    assert reply["reviewer"] == "rules (fallback)"


def test_overload_that_never_clears_falls_back_after_max_attempts(tmp_path, make_event):
    s = settings(tmp_path, max_attempts=3)
    s.ensure_dirs()
    write_event(s.inbox, make_event(ticket=41))
    flaky = FlakyReviewer(99, api_error(anthropic.InternalServerError, 529))
    bridge = Bridge(s, flaky, sleep=no_sleep)
    asyncio.run(bridge.run_once())
    assert flaky.calls == 3
    assert bridge.store.get(41)["reviewer"] == "rules (fallback)"


def test_the_running_bridge_reviews_trades_as_they_arrive(tmp_path):
    s = settings(tmp_path)
    s.ensure_dirs()
    bridge = Bridge(s, RuleReviewer())

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(bridge.run(stop))
        await asyncio.sleep(0.1)
        import random
        rng = random.Random(3)
        for i in range(5):
            write_event(s.inbox, sim_event(500 + i, rng, 1_764_303_600_000))
        for _ in range(100):
            if len(list(s.outbox.glob("*.json"))) == 5:
                break
            await asyncio.sleep(0.05)
        status = json.loads(s.status_file.read_text(encoding="utf-8"))
        stop.set()
        await task
        return status

    status = asyncio.run(scenario())
    assert status["online"] is True and status["reviewer"] == "rules"
    assert len(list(s.outbox.glob("*.json"))) == 5
    assert json.loads(s.status_file.read_text(encoding="utf-8"))["online"] is False

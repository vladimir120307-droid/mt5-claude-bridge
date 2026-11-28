import json

import pytest

from bridge.events import EventError, parse_event, read_event, reply_for, write_json_atomic


def test_parse_a_closed_trade(make_event):
    t = parse_event(make_event())
    assert (t.ticket, t.symbol, t.side, t.reason) == (1001, "XAUUSD", "buy", "tp")
    assert t.open_time == "2025-11-28T03:20:00+00:00"
    assert t.held_minutes == 60.0
    assert t.net == 119.3
    assert t.r_multiple == 2.0            # 12 points won on a 6 point stop


def test_r_multiple_of_a_short_and_without_a_stop(make_event):
    short = parse_event(make_event(side="sell", open_price=1.0850, close_price=1.0865, sl=1.0865, tp=1.0820))
    assert short.r_multiple == -1.0
    assert parse_event(make_event(sl=0)).r_multiple is None


@pytest.mark.parametrize("bad, message", [
    ({"v": 2}, "wire version"),
    ({"side": "long"}, "buy or sell"),
    ({"volume": 0}, "positive"),
    ({"open_price": "abc"}, "bad value"),
])
def test_bad_events_are_rejected(make_event, bad, message):
    with pytest.raises(EventError, match=message):
        parse_event(make_event(**bad))


def test_missing_field(make_event):
    data = make_event()
    del data["close_price"]
    with pytest.raises(EventError, match="missing field close_price"):
        parse_event(data)


def test_unknown_close_reason_becomes_other(make_event):
    assert parse_event(make_event(reason="something new")).reason == "other"


def test_read_event_accepts_utf8_and_ansi(tmp_path, make_event):
    p = tmp_path / "1001.json"
    p.write_text(json.dumps(make_event(comment="Stop über Nacht"), ensure_ascii=False), encoding="utf-8")
    assert read_event(p).comment == "Stop über Nacht"
    p.write_bytes(json.dumps(make_event(comment="ü"), ensure_ascii=False).encode("cp1252"))
    assert read_event(p).comment == "ü"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(EventError, match="bad JSON"):
        read_event(p)


def test_atomic_write_leaves_no_temp_file(tmp_path, make_event):
    target = tmp_path / "1001.json"
    write_json_atomic(target, reply_for(parse_event(make_event()), {
        "verdict": "good", "summary": "Followed the plan.", "confidence": "high"}, "claude-opus-5-5", 1800))
    assert [p.name for p in tmp_path.iterdir()] == ["1001.json"]
    reply = json.loads(target.read_text(encoding="utf-8"))
    assert reply["verdict"] == "good" and reply["ticket"] == 1001 and reply["latency_ms"] == 1800


def test_closing_stop_defaults_to_the_opening_one(make_event):
    t = parse_event(make_event())
    assert (t.sl_close, t.tp_close) == (2344.0, 2362.0)
    moved = parse_event(make_event(sl_close=2356.0))
    assert moved.sl_close == 2356.0 and moved.r_multiple == 2.0    # R still counts from the opening stop

"""Write closed-trade events exactly as the EA does, to try the bridge without MetaTrader 5.

    python tools/simulate_ea.py --root demo_root --count 12 [--interval 1.5] [--seed 7]

Outcomes are random but plausible: target hits, stops, manual exits, and the odd trade without a
stop, priced with each symbol's contract size.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import time
from pathlib import Path

# symbol: (digits, base price, typical stop distance, contract size, commission per lot per side)
SYMBOLS = {
    "XAUUSD": (2, 2350.0, 6.0, 100, -3.5),
    "EURUSD": (5, 1.0850, 0.0015, 100_000, -3.5),
    "GBPUSD": (5, 1.2700, 0.0020, 100_000, -3.5),
    "US30": (1, 39000.0, 60.0, 1, 0.0),
}


def make_event(ticket: int, rng: random.Random, now_ms: int) -> dict:
    symbol = rng.choice(list(SYMBOLS))
    digits, base, stop, contract, commission = SYMBOLS[symbol]
    side = rng.choice(["buy", "sell"])
    sign = 1 if side == "buy" else -1
    volume = rng.choice([0.05, 0.1, 0.2, 0.5])
    entry = round(base * (1 + rng.uniform(-0.01, 0.01)), digits)
    sl = round(entry - sign * stop, digits)
    tp = round(entry + sign * 2 * stop, digits)
    roll = rng.random()
    if roll < 0.35:
        reason, exit_ = "tp", tp
    elif roll < 0.70:
        reason, exit_ = "sl", round(sl - sign * stop * rng.uniform(0, 0.15), digits)     # some slippage
    elif roll < 0.93:
        reason, exit_ = "client", round(entry + sign * stop * rng.uniform(-0.8, 1.4), digits)
    else:
        reason, sl, exit_ = "client", 0.0, round(entry + sign * stop * rng.uniform(-2.5, 1.5), digits)
    profit = round((exit_ - entry) * sign * volume * contract, 2)
    held_ms = rng.randint(4, 300) * 60_000
    return {
        "v": 1, "ticket": ticket, "position_id": ticket - 1, "symbol": symbol, "side": side,
        "volume": volume, "open_price": entry, "close_price": exit_,
        "open_time_ms": now_ms - held_ms, "close_time_ms": now_ms,
        "profit": profit, "commission": round(2 * commission * volume, 2), "swap": 0.0,
        "sl": sl, "tp": tp, "sl_close": sl, "tp_close": tp, "reason": reason, "magic": 0, "comment": f"[{reason}]",
        "account": 5012345, "server": "Demo-Server",
    }


def write_event(inbox: Path, event: dict) -> Path:
    """Same two steps as the EA: write <deal>.tmp, then rename it to <deal>.json."""
    inbox.mkdir(parents=True, exist_ok=True)
    tmp = inbox / f"{event['ticket']}.tmp"
    tmp.write_text(json.dumps(event, separators=(",", ":")), encoding="utf-8")
    final = inbox / f"{event['ticket']}.json"
    os.replace(tmp, final)
    return final


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", required=True, help="TradeBridge folder the bridge watches")
    ap.add_argument("--count", type=int, default=10)
    ap.add_argument("--interval", type=float, default=0.0, help="seconds between trades")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--first-ticket", type=int, default=880_001)
    a = ap.parse_args(argv)
    rng = random.Random(a.seed)
    inbox = Path(a.root) / "inbox"
    for i in range(a.count):
        event = make_event(a.first_ticket + 2 * i, rng, int(time.time() * 1000))
        write_event(inbox, event)
        print(f"deal {event['ticket']}: {event['side']} {event['symbol']} {event['volume']} closed by {event['reason']}, "
              f"profit {event['profit']:+.2f}")
        if a.interval and i + 1 < a.count:
            time.sleep(a.interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

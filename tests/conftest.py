import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))


def event(**over) -> dict:
    """A closed trade as the EA writes it: a buy of 0.1 XAUUSD that hit its target."""
    data = {
        "v": 1, "ticket": 1001, "position_id": 1000, "symbol": "XAUUSD", "side": "buy", "volume": 0.1,
        "open_price": 2350.0, "close_price": 2362.0, "open_time_ms": 1_764_300_000_000,
        "close_time_ms": 1_764_303_600_000, "profit": 120.0, "commission": -0.7, "swap": 0.0,
        "sl": 2344.0, "tp": 2362.0, "reason": "tp", "magic": 0, "comment": "[tp 2362.00]",
        "account": 5012345, "server": "Demo-Server",
    }
    data.update(over)
    return data


@pytest.fixture
def make_event():
    return event

"""Reading the bridge's heartbeat (status.json), for the dashboard and the MCP server."""
from __future__ import annotations

import json
import time
from pathlib import Path

STALE_AFTER_S = 6.0   # the bridge writes every 2 s


def read_status(path: Path, now: float | None = None) -> dict:
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"online": False, "reason": "no heartbeat yet: the bridge has not run in this folder"}
    except (OSError, json.JSONDecodeError) as exc:
        return {"online": False, "reason": f"heartbeat unreadable: {exc}"}
    now = time.time() if now is None else now
    age = round(now - data.get("ts_ms", 0) / 1000, 1)
    data["age_s"] = age
    if data.get("online") and age > STALE_AFTER_S:
        data["online"] = False
        data["reason"] = f"no heartbeat for {age:.0f} s"
    return data

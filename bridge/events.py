"""The closed-trade event the EA writes, and the reply the bridge writes back.

The EA writes inbox/<deal>.tmp and then renames it to inbox/<deal>.json, so the bridge only ever
reads complete files. The bridge answers the same way in outbox/.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

WIRE_VERSION = 1
SIDES = ("buy", "sell")
REASONS = ("client", "mobile", "web", "expert", "sl", "tp", "so", "rollover", "vmargin", "split", "other")


class EventError(ValueError):
    """An event file that cannot be read as a closed trade."""


@dataclass(frozen=True)
class ClosedTrade:
    ticket: int            # the closing deal
    position_id: int
    symbol: str
    side: str              # direction of the position that closed
    volume: float
    open_price: float
    close_price: float
    open_time: str         # ISO-8601, UTC
    close_time: str
    profit: float
    commission: float
    swap: float
    sl: float              # the stop the position opened with; 0 when it had none
    tp: float
    reason: str            # what closed it: sl, tp, client, expert, so (stop out) ...
    magic: int
    comment: str
    account: int
    server: str
    sl_close: float = 0.0  # the stop when it closed (a trailing stop moves it)
    tp_close: float = 0.0

    @property
    def net(self) -> float:
        return round(self.profit + self.commission + self.swap, 2)

    @property
    def r_multiple(self) -> float | None:
        """The price move in units of the initial risk (entry to stop); None without a stop."""
        risk = abs(self.open_price - self.sl) if self.sl else 0.0
        if risk <= 0:
            return None
        move = self.close_price - self.open_price if self.side == "buy" else self.open_price - self.close_price
        return round(move / risk, 2)

    @property
    def held_minutes(self) -> float | None:
        try:
            opened = datetime.fromisoformat(self.open_time)
            closed = datetime.fromisoformat(self.close_time)
        except ValueError:
            return None
        return round((closed - opened).total_seconds() / 60, 1)

    def to_dict(self) -> dict:
        return asdict(self)

    def facts(self) -> dict:
        """Everything a reviewer needs: the fields plus net, R and holding time."""
        return self.to_dict() | {"net": self.net, "r_multiple": self.r_multiple, "held_minutes": self.held_minutes}


def _iso(ms) -> str:
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat(timespec="seconds")


def parse_event(data) -> ClosedTrade:
    if not isinstance(data, dict):
        raise EventError("not a JSON object")
    if data.get("v") != WIRE_VERSION:
        raise EventError(f"unknown wire version {data.get('v')!r}")
    side = str(data.get("side", "")).lower()
    if side not in SIDES:
        raise EventError(f"side must be buy or sell, not {side!r}")
    reason = str(data.get("reason", "other")).lower()
    try:
        trade = ClosedTrade(
            ticket=int(data["ticket"]),
            position_id=int(data["position_id"]),
            symbol=str(data["symbol"]),
            side=side,
            volume=float(data["volume"]),
            open_price=float(data["open_price"]),
            close_price=float(data["close_price"]),
            open_time=_iso(data["open_time_ms"]),
            close_time=_iso(data["close_time_ms"]),
            profit=float(data["profit"]),
            commission=float(data.get("commission", 0.0)),
            swap=float(data.get("swap", 0.0)),
            sl=float(data.get("sl", 0.0)),
            tp=float(data.get("tp", 0.0)),
            reason=reason if reason in REASONS else "other",
            magic=int(data.get("magic", 0)),
            comment=str(data.get("comment", "")),
            account=int(data.get("account", 0)),
            server=str(data.get("server", "")),
            sl_close=float(data.get("sl_close", data.get("sl", 0.0))),
            tp_close=float(data.get("tp_close", data.get("tp", 0.0))),
        )
    except KeyError as exc:
        raise EventError(f"missing field {exc.args[0]}") from None
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise EventError(f"bad value: {exc}") from None
    if trade.ticket <= 0 or trade.volume <= 0:
        raise EventError("ticket and volume must be positive")
    return trade


def read_event(path: Path) -> ClosedTrade:
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:          # an EA built without CP_UTF8 writes the ANSI code page
        text = raw.decode("cp1252", errors="replace")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise EventError(f"bad JSON: {exc.msg}") from None
    return parse_event(data)


def write_json_atomic(path: Path, obj) -> None:
    """Write beside the target, then rename over it: a reader sees the old file or the new one, never half."""
    path = Path(path)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def reply_for(trade: ClosedTrade, review: dict, reviewer: str, latency_ms: int) -> dict:
    """What the panel shows: the verdict, a one-line summary and who reviewed it."""
    return {
        "v": WIRE_VERSION,
        "ticket": trade.ticket,
        "symbol": trade.symbol,
        "verdict": review["verdict"],
        "summary": review["summary"],
        "confidence": review["confidence"],
        "reviewer": reviewer,
        "latency_ms": latency_ms,
    }

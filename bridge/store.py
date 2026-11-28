"""Audit log: every closed trade and its review, in one SQLite file beside the inbox.

The bridge writes it; the dashboard and the MCP server read it from their own processes (WAL mode
lets them read while the bridge writes).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import Counter
from pathlib import Path

from .events import ClosedTrade

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    ticket      INTEGER PRIMARY KEY,
    received_at TEXT NOT NULL,
    trade       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    ticket      INTEGER PRIMARY KEY REFERENCES trades(ticket),
    reviewed_at TEXT NOT NULL,
    reviewer    TEXT NOT NULL,
    latency_ms  INTEGER NOT NULL,
    review      TEXT NOT NULL,
    error       TEXT
);
"""

_SELECT = """
SELECT t.ticket, t.received_at, t.trade, r.reviewed_at, r.reviewer, r.latency_ms, r.review, r.error
FROM trades t LEFT JOIN reviews r ON r.ticket = t.ticket
"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def add_trade(self, trade: ClosedTrade) -> bool:
        """False when this deal is already logged (the EA sent it twice, or the bridge restarted)."""
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO trades (ticket, received_at, trade) VALUES (?, ?, ?)",
                (trade.ticket, _now(), json.dumps(trade.to_dict())),
            )
            return cur.rowcount == 1

    def add_review(self, ticket: int, review: dict, reviewer: str, latency_ms: int, error: str | None = None) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO reviews (ticket, reviewed_at, reviewer, latency_ms, review, error)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (ticket, _now(), reviewer, int(latency_ms), json.dumps(review, ensure_ascii=False), error),
            )

    def pending(self) -> list[ClosedTrade]:
        """Logged trades with no review yet, oldest first (after a restart these are reviewed first)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT trade FROM trades WHERE ticket NOT IN (SELECT ticket FROM reviews) ORDER BY received_at, ticket"
            ).fetchall()
        return [ClosedTrade(**json.loads(r["trade"])) for r in rows]

    def recent(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._db.execute(_SELECT + " ORDER BY t.received_at DESC, t.ticket DESC LIMIT ?", (int(limit),)).fetchall()
        return [self._row(r) for r in rows]

    def get(self, ticket: int) -> dict | None:
        with self._lock:
            row = self._db.execute(_SELECT + " WHERE t.ticket = ?", (int(ticket),)).fetchone()
        return self._row(row) if row else None

    def stats(self) -> dict:
        with self._lock:
            rows = self._db.execute(_SELECT).fetchall()
        items = [self._row(r) for r in rows]
        reviewed = [i for i in items if i["review"]]
        nets = [i["trade"]["net"] for i in items]
        verdicts = Counter(i["review"]["verdict"] for i in reviewed)
        latencies = [i["latency_ms"] for i in reviewed if i["latency_ms"] is not None]
        return {
            "trades": len(items),
            "reviewed": len(reviewed),
            "pending": len(items) - len(reviewed),
            "verdicts": {v: verdicts.get(v, 0) for v in ("good", "acceptable", "poor")},
            "net": round(sum(nets), 2),
            "win_rate": round(sum(1 for n in nets if n > 0) / len(nets), 3) if nets else None,
            "avg_latency_ms": round(sum(latencies) / len(latencies)) if latencies else None,
            "fallback_reviews": sum(1 for i in reviewed if "fallback" in (i["reviewer"] or "")),
        }

    def close(self) -> None:
        self._db.close()

    @staticmethod
    def _row(row: sqlite3.Row) -> dict:
        trade = ClosedTrade(**json.loads(row["trade"]))
        return {
            "ticket": row["ticket"],
            "received_at": row["received_at"],
            "trade": trade.facts(),
            "review": json.loads(row["review"]) if row["review"] else None,
            "reviewer": row["reviewer"],
            "reviewed_at": row["reviewed_at"],
            "latency_ms": row["latency_ms"],
            "error": row["error"],
        }

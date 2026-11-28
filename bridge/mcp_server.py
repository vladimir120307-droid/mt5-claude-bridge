"""MCP server over stdio, so Claude Desktop, Claude Code or any MCP client can ask about your trades.

The tools read the bridge's audit log, plus live positions when the MetaTrader5 package and a
running terminal are there. All of them are read-only: no tool places, changes or closes an order.

    python -m bridge.mcp_server [--root <TradeBridge folder>]

Claude Desktop (claude_desktop_config.json):

    {"mcpServers": {"trade-bridge": {"command": "python",
                                     "args": ["-m", "bridge.mcp_server"],
                                     "cwd": "<path to mt5-claude-bridge>"}}}

It speaks JSON-RPC 2.0, one message per line, with nothing but protocol on stdout (logs go to
stderr), using only the standard library.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys

from . import __version__
from .config import Settings
from .status import read_status
from .store import Store

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

_NO_ARGS = {"type": "object", "properties": {}, "additionalProperties": False}

TOOLS = [
    {
        "name": "recent_reviews",
        "description": "The latest closed trades with their reviews (verdict, summary, what went right and wrong), newest first.",
        "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 200,
                                                                    "description": "How many trades, default 10"}},
                        "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "trade_review",
        "description": "One closed trade and its full review, by the closing deal ticket.",
        "inputSchema": {"type": "object", "properties": {"ticket": {"type": "integer"}}, "required": ["ticket"],
                        "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "review_stats",
        "description": "Totals over the whole log: trades, verdict counts, win rate, net result, review latency.",
        "inputSchema": _NO_ARGS,
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "bridge_status",
        "description": "Whether the bridge is running, which reviewer it uses and how many trades wait in its queue.",
        "inputSchema": _NO_ARGS,
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "open_positions",
        "description": "Open positions in the running MetaTrader 5 terminal (needs the MetaTrader5 Python package). Read-only.",
        "inputSchema": _NO_ARGS,
        "annotations": {"readOnlyHint": True},
    },
]


def _error(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


class McpServer:
    def __init__(self, settings: Settings):
        self.s = settings
        self.store = Store(settings.db_path)
        self.tools = {
            "recent_reviews": self.recent_reviews,
            "trade_review": self.trade_review,
            "review_stats": self.store.stats,
            "bridge_status": lambda: read_status(self.s.status_file),
            "open_positions": open_positions,
        }

    # -------------------------------------------------------------- protocol
    def handle(self, msg) -> dict | None:
        if not isinstance(msg, dict):
            return _error(None, -32600, "invalid request")
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:                       # a notification, e.g. notifications/initialized
            return None
        try:
            if method == "initialize":
                result = self._initialize(msg.get("params") or {})
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self._call(msg.get("params") or {})
            else:
                return _error(mid, -32601, f"method not found: {method}")
        except Exception as exc:              # report it to the client rather than dying
            return _error(mid, -32603, f"{type(exc).__name__}: {exc}")
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def _initialize(self, params: dict) -> dict:
        asked = params.get("protocolVersion")
        return {
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "trade-bridge", "version": __version__},
            "instructions": "Read-only access to closed MT5 trades and their reviews. Tickets are closing deal tickets.",
        }

    def _call(self, params: dict) -> dict:
        name = params.get("name")
        fn = self.tools.get(name)
        if fn is None:
            return {"content": [{"type": "text", "text": f"unknown tool: {name}"}], "isError": True}
        try:
            data = fn(**(params.get("arguments") or {}))
        except (TypeError, ValueError, KeyError) as exc:
            return {"content": [{"type": "text", "text": f"{name}: {exc}"}], "isError": True}
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=1)}], "isError": False}

    # ----------------------------------------------------------------- tools
    def recent_reviews(self, limit: int = 10) -> dict:
        limit = int(limit)
        if not 1 <= limit <= 200:
            raise ValueError("limit must be 1 to 200")
        return {"items": self.store.recent(limit)}

    def trade_review(self, ticket: int) -> dict:
        item = self.store.get(int(ticket))
        if item is None:
            raise KeyError(f"no closed trade with deal ticket {ticket} in the log")
        return item


def open_positions() -> dict:
    try:
        import MetaTrader5 as mt5  # Windows only, optional
    except ImportError:
        return {"available": False, "reason": "the MetaTrader5 package is not installed (pip install MetaTrader5)"}
    if not mt5.initialize():
        return {"available": False, "reason": f"no running terminal: {mt5.last_error()}"}
    try:
        positions = mt5.positions_get() or ()
        return {"available": True, "positions": [
            {"ticket": p.ticket, "symbol": p.symbol, "side": "buy" if p.type == mt5.POSITION_TYPE_BUY else "sell",
             "volume": p.volume, "open_price": p.price_open, "sl": p.sl, "tp": p.tp, "profit": p.profit}
            for p in positions]}
    finally:
        mt5.shutdown()


def serve(server: McpServer, stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            reply = _error(None, -32700, "parse error")
        else:
            reply = server.handle(msg)
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="MCP server for the trade bridge (stdio).")
    ap.add_argument("--root", help="TradeBridge folder (default: MT5 Common\\Files\\TradeBridge)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    for stream in (sys.stdin, sys.stdout):
        stream.reconfigure(encoding="utf-8")
    serve(McpServer(Settings.from_env(a.root)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

import asyncio
import json
import subprocess
import sys

from fastapi.testclient import TestClient

from bridge.config import Settings
from bridge.dashboard import create_app
from bridge.reviewer import RuleReviewer
from bridge.service import Bridge
from conftest import ROOT
from simulate_ea import write_event


def filled_root(tmp_path, make_event):
    s = Settings(root=tmp_path / "TradeBridge")
    s.ensure_dirs()
    write_event(s.inbox, make_event(ticket=71))
    write_event(s.inbox, make_event(ticket=72, sl=0, reason="client"))
    bridge = Bridge(s, RuleReviewer())
    asyncio.run(bridge.run_once())
    bridge.store.close()
    return s


def rpc(root, messages):
    """Run the MCP server as a client would: one JSON-RPC message per line on stdin."""
    lines = "\n".join(json.dumps(m) for m in messages) + "\n"
    out = subprocess.run([sys.executable, "-m", "bridge.mcp_server", "--root", str(root)], input=lines,
                         capture_output=True, text=True, encoding="utf-8", cwd=ROOT, timeout=60)
    assert out.returncode == 0, out.stderr
    return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]


def test_mcp_server_over_stdio(tmp_path, make_event):
    s = filled_root(tmp_path, make_event)
    replies = rpc(s.root, [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "recent_reviews", "arguments": {"limit": 5}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "trade_review", "arguments": {"ticket": 72}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "trade_review", "arguments": {"ticket": 999}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "review_stats"}},
        {"jsonrpc": "2.0", "id": 7, "method": "resources/list"},
    ])
    by_id = {r["id"]: r for r in replies}
    assert len(replies) == 7                                   # the notification gets no reply
    assert by_id[1]["result"]["protocolVersion"] == "2025-06-18"
    assert by_id[1]["result"]["serverInfo"]["name"] == "trade-bridge"
    names = {t["name"] for t in by_id[2]["result"]["tools"]}
    assert names == {"recent_reviews", "trade_review", "review_stats", "bridge_status", "open_positions"}
    recent = json.loads(by_id[3]["result"]["content"][0]["text"])
    assert [i["ticket"] for i in recent["items"]] == [72, 71]
    one = json.loads(by_id[4]["result"]["content"][0]["text"])
    assert one["review"]["verdict"] == "poor" and "no_stop_loss" in one["review"]["rule_flags"]
    assert by_id[5]["result"]["isError"] is True
    stats = json.loads(by_id[6]["result"]["content"][0]["text"])
    assert stats["trades"] == 2 and stats["verdicts"] == {"good": 1, "acceptable": 0, "poor": 1}
    assert by_id[7]["error"]["code"] == -32601


def test_dashboard_api(tmp_path, make_event):
    s = filled_root(tmp_path, make_event)
    client = TestClient(create_app(s))
    page = client.get("/")
    assert page.status_code == 200 and "<title>Trade Bridge</title>" in page.text
    rows = client.get("/api/reviews").json()
    assert [r["ticket"] for r in rows] == [72, 71]
    assert rows[0]["trade"]["r_multiple"] is None and rows[1]["trade"]["r_multiple"] == 2.0
    assert client.get("/api/reviews/71").json()["review"]["verdict"] == "good"
    assert client.get("/api/reviews/5").status_code == 404
    assert client.get("/api/stats").json()["reviewed"] == 2
    status = client.get("/api/status").json()
    assert status["online"] is False                         # run_once writes no heartbeat

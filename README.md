# MT5 to Claude trade bridge

Every trade that closes in MetaTrader 5 gets a written review from Claude a few seconds later: on a
panel on the chart, in an audit log, on a local dashboard, and to Claude Desktop through an MCP server.

![Dashboard: 16 simulated closed trades and their reviews](docs/dashboard.jpg)

*16 trades from the EA simulator, reviewed by the built-in rule reviewer (no API key in this environment).*

## How it fits together

```
 MetaTrader 5                                   Python, same PC
 ClaudeTradeBridge.mq5                          bridge/service.py
   OnTradeTransaction --> inbox/<deal>.json --> review: Claude (rate-limited, retried)
   OnTimer, 250 ms   <-- outbox/<deal>.json <--+   or the rule reviewer
   panel on the chart                           +--> audit.db (SQLite) --> dashboard, 127.0.0.1:8765
                                                |                      --> MCP server (stdio), Claude Desktop
                                                +--> status.json, every 2 s (the panel shows online/offline)
```

The folders live in the terminal's shared `Common\Files\TradeBridge`, which MQL5 opens with `FILE_COMMON`.

## Why MetaTrader never waits

- `OnTradeTransaction` fires the moment the closing deal is added (`TRADE_TRANSACTION_DEAL_ADD` with
  `DEAL_ENTRY_OUT`, `OUT_BY` or `INOUT`). The EA reads the deal and its opening deal, writes about
  500 bytes of JSON and returns: no `WebRequest`, no DLL, no socket to wait on.
- Both sides write `<deal>.tmp` and rename it to `<deal>.json`, so nobody reads half a file.
- Python checks the inbox every 100 ms and reviews in async workers. A token bucket keeps Claude
  requests under a per-minute cap; the SDK retries 429 and 5xx with backoff; what still fails is
  retried a few more times, then the rule reviewer answers, so every closed trade gets a reply.
- If Python is not running, trades wait in the inbox and are reviewed when it starts. A deal sent
  twice is logged once.

## The review

`bridge/reviewer.py` calls Claude with the Anthropic Python SDK: `claude-opus-5-5`, effort `medium`,
structured outputs against a JSON schema, so the answer always parses:

```json
{"verdict": "good | acceptable | poor", "summary": "...", "went_right": ["..."], "went_wrong": ["..."],
 "missed_setup": "...", "rule_flags": ["no_stop_loss", "loss_beyond_stop", "early_exit"], "confidence": "low | medium | high"}
```

It judges the process, not the result: a loss that respected the stop can be good, a winner without a
stop is poor. Put your own rules in `TradeBridge/rules.md` and they go with every review. A refusal, a
truncated answer or one off the schema is caught; server-side refusal fallback is on.

The rule reviewer (`RuleReviewer`) needs no key: stop present, loss beyond 1R, stop out, early manual
exit, costs against profit. It runs the demo and covers for Claude when the API cannot be reached.

## Run it

```
pip install -r requirements.txt
python tools/simulate_ea.py --root demo_root --count 12    # closed trades as the EA writes them
python -m bridge.service --root demo_root                  # Claude if ANTHROPIC_API_KEY is set, else rules
python -m bridge.dashboard --root demo_root                # http://127.0.0.1:8765
python -m bridge.mcp_server --root demo_root               # stdio, for an MCP client
```

With MetaTrader 5: copy `mql5/Experts/ClaudeTradeBridge.mq5` into `MQL5\Experts`, compile it, attach
it to any chart, and run the bridge without `--root`. Inputs: the folder name, the panel's poll
interval, and an optional magic number filter.

Claude Desktop, `claude_desktop_config.json`:

```json
{"mcpServers": {"trade-bridge": {"command": "python", "args": ["-m", "bridge.mcp_server"],
                                 "cwd": "C:\\path\\to\\mt5-claude-bridge"}}}
```

MCP tools, all read-only: `recent_reviews`, `trade_review`, `review_stats`, `bridge_status`, and
`open_positions` (live, needs the `MetaTrader5` package and a running terminal).

## Tests

`python -m pytest`: 26 tests. They cover the wire format and atomic files, the rate limiter, the rule
reviews, the Claude request (structured output, fallback, refusal, schema errors) against a fake
client, retries and fallback on 429, 529 and 401, the live loop, the MCP server over stdio and the
dashboard API.

## Limits

- The Claude reviewer is tested against a mocked API; the screenshot shows the rule reviewer.
- The EA compiles in MetaEditor 5 (build 6361) with 0 errors and 0 warnings. It has not yet run
  against a live or demo account here, so closing a real trade end to end is still to be shown.
- Bars around the trade are not sent yet. The prompt takes them (`context["bars"]`); the next step is
  reading M15 bars with the `MetaTrader5` package when the trade arrives.
- Windows only on the MetaTrader side, like MetaTrader 5 itself.

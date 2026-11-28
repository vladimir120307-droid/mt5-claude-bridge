"""Where the bridge reads and writes, and which reviewer it uses.

Every value can come from the environment, so the EA and the Python side agree on one folder
without editing code: TRADEBRIDGE_DIR, TRADEBRIDGE_POLL_MS, TRADEBRIDGE_REVIEWER, TRADEBRIDGE_MODEL,
TRADEBRIDGE_EFFORT, TRADEBRIDGE_RPM and TRADEBRIDGE_WORKERS.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def mt5_common_files() -> Path:
    """The terminal's shared Files folder: the one MQL5 opens with FILE_COMMON."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "MetaQuotes" / "Terminal" / "Common" / "Files"
    return Path.home() / ".tradebridge"


@dataclass(frozen=True)
class Settings:
    root: Path
    poll_ms: int = 100                 # how often the inbox is checked
    reviewer: str = "offline"          # "claude", or "offline" (rule-based, no API key needed)
    model: str = "claude-opus-5-5"
    effort: str = "medium"             # low / medium / high / xhigh / max
    requests_per_minute: int = 20      # Claude requests the bridge allows itself
    workers: int = 2                   # reviews in flight at once
    max_attempts: int = 4              # per trade, on top of the SDK's own retries

    @classmethod
    def from_env(cls, root: str | os.PathLike | None = None, **overrides) -> "Settings":
        env = os.environ
        has_credentials = bool(env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN"))
        values = {
            "root": Path(root or env.get("TRADEBRIDGE_DIR") or mt5_common_files() / "TradeBridge"),
            "poll_ms": int(env.get("TRADEBRIDGE_POLL_MS", "100")),
            "reviewer": env.get("TRADEBRIDGE_REVIEWER") or ("claude" if has_credentials else "offline"),
            "model": env.get("TRADEBRIDGE_MODEL", "claude-opus-5-5"),
            "effort": env.get("TRADEBRIDGE_EFFORT", "medium"),
            "requests_per_minute": int(env.get("TRADEBRIDGE_RPM", "20")),
            "workers": int(env.get("TRADEBRIDGE_WORKERS", "2")),
        }
        values.update({k: v for k, v in overrides.items() if v is not None})
        if values.get("root") is not None:
            values["root"] = Path(values["root"])
        return cls(**values)

    @property
    def inbox(self) -> Path:
        """Closed trades from the EA, one <deal>.json each."""
        return self.root / "inbox"

    @property
    def outbox(self) -> Path:
        """Reviews for the panel, one <deal>.json each; the EA deletes a file once shown."""
        return self.root / "outbox"

    @property
    def processed(self) -> Path:
        return self.root / "processed"

    @property
    def db_path(self) -> Path:
        return self.root / "audit.db"

    @property
    def status_file(self) -> Path:
        """The bridge's heartbeat, read by the panel, the dashboard and the MCP server."""
        return self.root / "status.json"

    def ensure_dirs(self) -> None:
        for folder in (self.inbox, self.outbox, self.processed):
            folder.mkdir(parents=True, exist_ok=True)

"""Local web dashboard: the review log in a browser, refreshed every two seconds.

    python -m bridge.dashboard [--root DIR] [--port 8765]

It binds to 127.0.0.1 only and reads the same audit log the bridge writes.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

from .config import Settings
from .status import read_status
from .store import Store

PAGE = Path(__file__).parent / "static" / "index.html"


def create_app(settings: Settings) -> FastAPI:
    store = Store(settings.db_path)
    page = PAGE.read_text(encoding="utf-8")
    app = FastAPI(title="Trade Bridge", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return page

    @app.get("/api/reviews")
    def reviews(limit: int = 50) -> list[dict]:
        return store.recent(max(1, min(limit, 500)))

    @app.get("/api/reviews/{ticket}")
    def review(ticket: int) -> dict:
        item = store.get(ticket)
        if item is None:
            raise HTTPException(status_code=404, detail="no such deal in the log")
        return item

    @app.get("/api/stats")
    def stats() -> dict:
        return store.stats()

    @app.get("/api/status")
    def status() -> dict:
        return read_status(settings.status_file)

    return app


def main(argv=None) -> int:
    import uvicorn

    ap = argparse.ArgumentParser(description="Trade bridge dashboard (local only).")
    ap.add_argument("--root", help="TradeBridge folder (default: MT5 Common\\Files\\TradeBridge)")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args(argv)
    uvicorn.run(create_app(Settings.from_env(a.root)), host="127.0.0.1", port=a.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

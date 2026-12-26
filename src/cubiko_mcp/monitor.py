"""An optional read-only screen for a Pi with a desktop: a page on a local port of its own.

It shows what the server already knows and never contacts the Cubiko. It has no
buttons and needs no token, so it must stay on a loopback address.
"""

import logging
import threading
import time
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from . import __version__, jobs
from .audit import AuditLog
from .machine import Machine
from .routines import Runner

log = logging.getLogger(__name__)

PAGE = Path(__file__).with_name("monitor.html")
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'",
    "X-Frame-Options": "DENY",
}


def snapshot(machine: Machine, runner: Runner, audit: AuditLog, started: float) -> dict[str, Any]:
    now = time.monotonic()
    calls = [
        {**{key: value for key, value in call.items() if key != "began"}, "seconds": call.get("seconds", round(now - call["began"], 1))}
        for call in reversed(list(audit.calls))
    ]
    return {
        "version": __version__,
        "seconds_running": round(now - started),
        "machine": machine.last_known(),
        "job": jobs.progress(runner.job) if runner.job else None,
        "mcp": {
            "calls": audit.call_count,
            "errors": audit.error_count,
            "clients": [{"name": name, "last_heard": seen} for name, seen in list(audit.clients.items())],
            "recent": calls[:20],
        },
        "lines": list(audit.lines)[-150:],
        "audit_problem": audit.problem,
    }


def build_monitor(machine: Machine, runner: Runner, audit: AuditLog) -> Starlette:
    started = time.monotonic()

    async def page(_: Request) -> HTMLResponse:
        return HTMLResponse(PAGE.read_text("utf-8"), headers=HEADERS)

    async def data(_: Request) -> JSONResponse:
        return JSONResponse(snapshot(machine, runner, audit, started), headers=HEADERS)

    # The host check keeps websites from reading this through a name that points to this computer.
    hosts = Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    return Starlette(routes=[Route("/", page), Route("/data", data)], middleware=[hosts])


def start(app: Starlette, port: int) -> uvicorn.Server:
    """Serve the screen in the background. If it fails, the MCP server goes on without it."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))

    def run() -> None:
        try:
            server.run()
        except SystemExit:
            log.error("The screen could not start on port %s", port)

    threading.Thread(target=run, daemon=True, name="monitor").start()
    return server

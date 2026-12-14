"""Entrypoint: python -m zargar.main"""
from __future__ import annotations

import atexit
import contextlib
import logging
import logging.handlers
import os
import signal
import sys
import pathlib

import uvicorn

from .api.app import create_app
from .config import get_config


LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s %(message)s"


def configure_logging(log_path: "pathlib.Path", *, stream=None) -> "logging.handlers.QueueListener":
    """Root logging through a QUEUE (2026-09-16 stall #5): the event loop only enqueues; the rotating file handler
    and the console handler write on the listener thread. A slow disk or a locked log file can no longer stall the
    engine's loop for 51 s the way the synchronous FileHandler did. Returns the started listener (stop it at exit).
    F69 (2026-09-08): 50 MB x 10 keeps days of evidence; httpx's per-poll INFO line is the bulk of it."""
    import queue
    from logging.handlers import QueueHandler, QueueListener
    file_handler = logging.handlers.RotatingFileHandler(log_path, maxBytes=50_000_000, backupCount=10, encoding="utf-8")
    console = logging.StreamHandler(stream) if stream is not None else logging.StreamHandler()
    plain = logging.Formatter("%(message)s")             # the QueueHandler already formatted the line (prepare())
    file_handler.setFormatter(plain); console.setFormatter(plain)
    q: "queue.SimpleQueue" = queue.SimpleQueue()
    listener = QueueListener(q, console, file_handler, respect_handler_level=True)
    listener.start()
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, handlers=[QueueHandler(q)], force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return listener


_PRIORITY_CLASSES = {"normal": 0x0020, "above_normal": 0x8000, "high": 0x0080}


def raise_process_priority(level: str | None = None) -> str:
    """Windows: run the engine above other desktop apps (2026-10-05: Discord/Teams/sign-in bursts and a build froze the
    event loop 12-53 s while the engine itself was idle). `ZARGAR_PROCESS_PRIORITY` = normal | above_normal (default) |
    high. A no-op elsewhere; never fatal. Returns what was applied."""
    level = (level or os.environ.get("ZARGAR_PROCESS_PRIORITY") or "above_normal").strip().lower()
    if sys.platform != "win32" or level not in _PRIORITY_CLASSES:
        return "unchanged"
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE          # a 64-bit pseudo-handle: the c_int default truncates it
        k32.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        k32.SetPriorityClass.restype = wintypes.BOOL
        if k32.SetPriorityClass(k32.GetCurrentProcess(), _PRIORITY_CLASSES[level]):
            return level
    except Exception:  # noqa: BLE001 - a priority is an optimisation, never a startup failure
        pass
    return "unchanged"


def main() -> None:
    config = get_config().model_copy(update={"scout_tips_only": True})
    # Always keep a rotating file log next to the package: the app usually runs
    # detached/hidden on Windows, and the 2026-08-25 feed outage was
    # undiagnosable because stdout went to a hidden window and nothing else.
    log_path = pathlib.Path(__file__).resolve().parent.parent / f"zargar-{config.port}.log"
    listener = configure_logging(log_path)
    atexit.register(listener.stop)
    boot = logging.getLogger("zargar.process")
    boot.warning("process starting pid=%s parent=%s argv=%s priority=%s", os.getpid(), os.getppid(), sys.argv,
                 raise_process_priority())
    # the 2026-09-08 stop left no shutdown line at all: say goodbye on every path we can see
    atexit.register(lambda: boot.warning("process exiting (atexit) pid=%s", os.getpid()))

    def _on_signal(signum, _frame):
        boot.warning("signal %s received pid=%s — shutting down", signum, os.getpid())
        raise SystemExit(0)

    for _sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None), getattr(signal, "SIGBREAK", None)):
        if _sig is not None:
            with contextlib.suppress(Exception):
                signal.signal(_sig, _on_signal)
    # Exposed to a network (phones via LAN/Tailscale) the token is the only gate —
    # never start reachable-and-open. Loopback (Tailscale Serve proxies to it) is fine.
    if config.host not in ("127.0.0.1", "localhost", "::1") and not (config.auth_token or config.google_client_id):
        raise SystemExit(
            f"refusing to bind {config.host}:{config.port} without sign-in — set ZARGAR_GOOGLE_CLIENT_ID "
            "(+ ZARGAR_GOOGLE_ALLOWED_EMAILS) or ZARGAR_AUTH_TOKEN in backend/.env (docs/AUTH.md)")
    app = create_app(config)
    # log_config=None (2026-10-08, a 3.7 s loop stall in StreamHandler.emit): uvicorn's default config gives its own
    # loggers synchronous console handlers, so every access line was written ON the event loop. Without it they
    # propagate to the root queue above and the listener thread writes them.
    uvicorn.run(app, host=config.host, port=config.port, log_level="info", log_config=None)


if __name__ == "__main__":
    main()

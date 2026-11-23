"""``stoop run module:app`` - serve an app in one process.

``--host-mode direct`` (default) uses the loop-free flpit dispatch;
``--host-mode rsgi`` runs the app through Granian's standard embedded RSGI
server on an asyncio loop (one loop-to-pool hop per request).
"""
from __future__ import annotations

import argparse
import importlib
import logging
import os
import sys
from typing import Any

__all__ = ["main", "load_app"]


def load_app(target: str) -> Any:
    module_name, _, attribute = target.partition(":")
    if not module_name:
        raise SystemExit(f"invalid app target {target!r}, expected 'module:attribute'")
    sys.path.insert(0, os.getcwd())
    module = importlib.import_module(module_name)
    app = getattr(module, attribute or "app")
    if callable(app) and not hasattr(app, "startup"):
        app = app()  # factory
    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="flpit-stoop")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="serve an application")
    run.add_argument("app", help="module:attribute (an app instance or a factory)")
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=8000)
    run.add_argument("--host-mode", choices=("direct", "rsgi"), default="direct")
    run.add_argument("--runtime-threads", type=int, default=1, help="Granian (tokio) I/O threads")
    run.add_argument("--dispatch-threads", type=int, default=1, help="Granian threads calling into Python")
    run.add_argument("--min-workers", type=int, default=None, help="flpit pool: workers created without delay")
    run.add_argument("--max-workers", type=int, default=None, help="flpit pool: hard upper bound")
    run.add_argument("--backlog", type=int, default=1024)
    run.add_argument("--http", choices=("auto", "1", "2"), default="auto")
    run.add_argument("--no-ws", action="store_true", help="disable websockets")
    run.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)

    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = load_app(args.app)
    if args.host_mode == "direct":
        from .server import Server
        Server(
            app, args.host, args.port,
            runtime_threads=args.runtime_threads, dispatch_threads=args.dispatch_threads,
            min_workers=args.min_workers, max_workers=args.max_workers,
            backlog=args.backlog, http=args.http, websockets=not args.no_ws,
        ).serve_forever()
    else:
        from .rsgi_host import serve_rsgi
        serve_rsgi(app, args.host, args.port, runtime_threads=args.runtime_threads,
                   backlog=args.backlog, websockets=not args.no_ws)


if __name__ == "__main__":  # pragma: no cover
    main()

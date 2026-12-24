"""Command line entry point: run the gateway, print status, validate config."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import logging.handlers
import os
import signal
import sys
from pathlib import Path

from . import __version__
from .config import AdapterConfig
from .gateway import Gateway
from .supervisor import Supervisor

DEFAULT_CONFIG = "/etc/onebot-adapter/adapter.json"
LOG = logging.getLogger("onebot_adapter")
# Keep strong references so a scheduled shutdown task is never garbage collected.
_SHUTDOWN_TASKS: set[asyncio.Task[Any]] = set()


def setup_logging(cfg: AdapterConfig) -> None:
    """Configure root logging (console + optional rotating file)."""
    level = getattr(logging, cfg.log.level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if cfg.log.console:
        console = logging.StreamHandler(stream=sys.stdout)
        console.setFormatter(fmt)
        root.addHandler(console)
    if cfg.log.file:
        path = Path(cfg.log.file)
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            path,
            maxBytes=cfg.log.max_bytes,
            backupCount=cfg.log.backups,
            encoding="utf-8",
        )
        handler.setFormatter(fmt)
        root.addHandler(handler)


async def _serve(cfg: AdapterConfig) -> None:
    """Run the gateway and supervisor until cancelled."""
    gateway = Gateway(cfg)
    supervisor = Supervisor(cfg, gateway)
    loop = asyncio.get_running_loop()

    def _shutdown() -> None:
        LOG.info("shutdown requested")
        task = asyncio.create_task(gateway.stop())
        _SHUTDOWN_TASKS.add(task)
        task.add_done_callback(_SHUTDOWN_TASKS.discard)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _shutdown)
        except (NotImplementedError, RuntimeError):
            # Windows event loops do not implement add_signal_handler.
            signal.signal(sig, lambda *_: _shutdown())

    await gateway.run(supervisor=supervisor)


def _cmd_status(cfg: AdapterConfig) -> int:
    """Print the runtime status JSON written by the running gateway."""
    if not cfg.status_file:
        print("status_file is not configured", file=sys.stderr)
        return 2
    path = Path(cfg.status_file)
    if not path.exists():
        print(f"no status file at {path} (gateway not running?)", file=sys.stderr)
        return 3
    print(json.dumps(json.loads(path.read_text(encoding="utf-8")), indent=2, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and dispatch."""
    parser = argparse.ArgumentParser(
        prog="onebot-adapter",
        description=f"OneBot V11 adapter gateway for AstrBot (v{__version__})",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("ONEBOT_ADAPTER_CONFIG", DEFAULT_CONFIG),
        help=f"path to adapter.json (default: %(default)s)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate the configuration and exit",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="print runtime status of a running instance and exit",
    )
    args = parser.parse_args(argv)

    try:
        cfg = AdapterConfig.load(args.config)
    except (OSError, ValueError) as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    if args.check:
        problems = cfg.validate()
        if problems:
            print("configuration problems:", file=sys.stderr)
            for problem in problems:
                print(f" - {problem}", file=sys.stderr)
            return 2
        print(f"configuration OK: {args.config}")
        return 0
    if args.status:
        return _cmd_status(cfg)

    setup_logging(cfg)
    LOG.info("onebot-adapter %s starting (config=%s)", __version__, args.config)
    LOG.info(
        "upstream=%s downstream=%s:%s%s",
        cfg.upstream.url,
        cfg.downstream.host,
        cfg.downstream.port,
        cfg.downstream.path,
    )
    try:
        asyncio.run(_serve(cfg))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

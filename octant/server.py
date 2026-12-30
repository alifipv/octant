"""Entry point for the Octant paper-trading desk.

Usage:
    python -m octant.server [--host 127.0.0.1] [--port 8765] [--no-browser] [--data-dir data]

Paper trading only: this process never creates or reads a wallet, never signs
anything, and never contacts an order endpoint. It reads public market data and
keeps a simulated ledger in ``data/``.
"""

from __future__ import annotations

import argparse
import errno
import os
import signal
import sys
import threading
import time
import webbrowser
from pathlib import Path

from . import __version__, config
from .desk import TradingDesk
from .provider import OctantMarketProvider
from .store import StateStore
from .web import SSEHub, create_server

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="octant",
        description=(
            "Octant — an eight-agent, paper-only trading desk for DEX memecoins on Solana and BSC, "
            "major cryptocurrencies on Binance spot and major forex pairs."
        ),
    )
    parser.add_argument("--host", default="127.0.0.1", help="interface to bind (default: 127.0.0.1, loopback only)")
    parser.add_argument("--port", type=int, default=8765, help="port to listen on (default: 8765; 0 picks a free port)")
    parser.add_argument("--no-browser", action="store_true", help="do not open the dashboard in the default browser")
    parser.add_argument(
        "--data-dir",
        default=str(DEFAULT_DATA_DIR),
        help="directory for state.json, ledger.jsonl and archives (default: ./data next to the package)",
    )
    parser.add_argument("--version", action="version", version=f"Octant {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    data_dir = Path(args.data_dir).expanduser().resolve()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Octant: cannot create data directory {data_dir}: {exc}", file=sys.stderr)
        return 2

    store = StateStore(data_dir)
    hub = SSEHub()
    provider = OctantMarketProvider()
    desk = TradingDesk(provider, store, on_update=hub.publish)

    try:
        server = create_server(args.host, args.port, desk, hub)
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", 10048)):
            print(
                f"Octant: {args.host}:{args.port} is already in use. "
                f"Another desk may be running; pick a free port with --port.",
                file=sys.stderr,
            )
        else:
            print(f"Octant: cannot bind {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 2

    host, port = server.server_address[0], server.server_address[1]
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    url = f"http://{display_host}:{port}/"

    # Start the market loop only after the listener is bound, so an immediate
    # browser refresh can never hit a dead port.
    desk.start()

    print("")
    print("  OCTANT  ·  eight-agent paper trading desk")
    print("  " + "─" * 52)
    print(f"  Dashboard   {url}")
    print(f"  API         {url}api/state   ·   {url}api/health   ·   {url}api/stream (SSE)")
    print(f"  Data        {data_dir}")
    print(f"  Mode        PAPER ONLY — virtual ${config.STARTING_BALANCE:,.2f}, no wallets, no real orders")
    print(f"  Mandate     max {config.MAX_POSITIONS} positions · ≤{int(config.MAX_POSITION_PCT * 100)}% of available cash per entry · "
          f"stop-loss chosen per session ({int(config.STOP_LOSS_MIN_PCT * 100)}%–{int(config.STOP_LOSS_MAX_PCT * 100)}%, "
          f"default {int(config.STOP_LOSS_PCT * 100)}%) · {config.FEE_RATE * 100:.2f}% fee per side")
    print(f"  Markets     DEX memecoins (Solana, BSC) · crypto majors (Binance) · FX majors (Yahoo Finance)")
    print(f"  Market data discovery every {int(config.DISCOVERY_INTERVAL_SEC)}s; "
          f"marks every {int(config.CYCLE_INTERVAL_SEC)}s · FX closed Fri 22:00 – Sun 21:00 UTC")
    print("  " + "─" * 52)
    print("  Press Ctrl+C to stop the desk.")
    print("")

    if not args.no_browser:
        def _open() -> None:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Timer(0.9, _open).start()

    stop_requested = threading.Event()

    def _request_stop(signum: int, _frame: object) -> None:
        stop_requested.set()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                if threading.current_thread() is threading.main_thread():
                    signal.signal(sig, _request_stop)
            except (ValueError, OSError):
                pass

    exit_code = 0
    try:
        server.timeout = 0.5
        while not stop_requested.is_set():
            server.handle_request()
    except KeyboardInterrupt:
        pass
    finally:
        server.stopping.set()
        hub.close()
        desk.stop()
        try:
            server.server_close()
        except Exception:
            pass
        print("\n  Octant stopped. Paper ledger and checkpoint are saved in " + str(data_dir))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

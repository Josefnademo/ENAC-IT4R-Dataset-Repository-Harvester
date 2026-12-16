#!/usr/bin/env python3
"""ENAC-IT4R Dataset & Repository Harvester - application entry point.

Usage
-----
    python run.py                                   # start the dashboard
    python run.py --port 9000 --open                # custom port, open browser
    python run.py --harvest --days 7                # headless 7-day harvest
    python run.py --harvest --from 2026-01-01 --to 2026-03-31 --type software

The packaged desktop build (``ENAC-IT4R-Harvester.exe`` /
``ENAC-IT4R-Harvester.app``) runs this file with no arguments at all: it opens
the browser on the first free port and prints the URL in its console window.
Only one dashboard ever runs per ``data/`` folder - a second launch finds the
instance recorded in ``data/instance.json``, probes ``/api/status`` and simply
brings that page back up in the browser.

EPFL ENAC-IT4R - IT for Research, School of Architecture, Civil and
Environmental Engineering.
"""

from __future__ import annotations

import argparse
import ctypes
import http.client
import json
import os
import socket
import sys
import threading
import urllib.request
import webbrowser

from backend import config
from backend.logger import configure_logging

#: Ports probed after the preferred one: a double-clicked launcher must never
#: die because another instance (or any other program) already holds 8080.
PORT_SCAN_TRIES = 20
#: A running instance answers /api/status in milliseconds; this only bounds the
#: wait on a port that some other program accepts connections on.
PROBE_TIMEOUT = 0.35
#: Console window title: the taskbar shows the app name, not the .exe path.
CONSOLE_TITLE = "ENAC-IT4R Dataset Harvester"
#: Direct opener for the single-instance probe: a loopback check must never be
#: routed through an HTTP proxy configured in the environment.
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def set_console_title(title: str = CONSOLE_TITLE) -> None:
    """Name the console window after the application (Windows only, best effort).

    A detached console - or a redirected stdout in CI - can refuse the call, and
    that must never stop the server from starting.
    """
    if os.name != "nt":
        return
    try:
        ctypes.windll.kernel32.SetConsoleTitleW(title)
    except Exception:  # pragma: no cover - depends on the host console
        pass


def _can_bind(host: str, port: int) -> bool:
    """True when *port* is free for us to listen on (probe socket closed again)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


def find_available_port(
    host: str, preferred_port: int, max_tries: int = PORT_SCAN_TRIES
) -> int:
    """First free TCP port in ``preferred_port .. preferred_port + max_tries - 1``.

    The probe binds a plain socket and closes it again, which behaves the same on
    Windows and macOS. ``SO_REUSEADDR`` is deliberately *not* set: on Windows it
    would let the probe bind a port another process is already listening on, so
    the fallback would never trigger.
    """
    last = preferred_port + max_tries - 1
    for candidate in range(preferred_port, last + 1):
        if _can_bind(host, candidate):
            return candidate
    raise RuntimeError(
        f"no free port between {preferred_port} and {last} on {host}; "
        "close the other instance or pass --port"
    )


def probe_instance(host: str, port: int, timeout: float = PROBE_TIMEOUT) -> dict:
    """``/api/status`` payload of a harvester listening on *port*, else ``None``.

    Only a JSON answer carrying this application's name counts, so any other
    program that happens to hold the port is ignored instead of being reused.
    """
    url = f"http://{host}:{port}/api/status"
    try:
        with _DIRECT_OPENER.open(url, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError, http.client.HTTPException):
        return None
    if isinstance(payload, dict) and payload.get("app") == config.APP_NAME:
        return payload
    return None


def read_instance_record() -> dict:
    """Parsed ``data/instance.json`` (``None`` when absent, stale or corrupt)."""
    try:
        payload = json.loads(config.INSTANCE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def find_running_instance(
    host: str, preferred_port: int, max_tries: int = PORT_SCAN_TRIES
) -> dict:
    """Describe the dashboard already serving this machine (``None`` if none).

    ``data/instance.json`` is the fast path: one probe, no scan. The port scan
    covers a handshake file that is missing or stale - a portable copy launched
    from another folder, a crash, or a deleted ``data/`` folder.
    """
    record = read_instance_record()
    if record is not None:
        port = record.get("port")
        if isinstance(port, int) and probe_instance(host, port) is not None:
            url = record.get("url")
            if not isinstance(url, str) or not url.startswith("http"):
                url = f"http://{host}:{port}/"
            return {"pid": record.get("pid"), "port": port, "url": url}

    for candidate in range(preferred_port, preferred_port + max_tries):
        if _can_bind(host, candidate):
            continue  # nothing listens on a free port - no instance there
        if probe_instance(host, candidate) is not None:
            return {
                "pid": None,
                "port": candidate,
                "url": f"http://{host}:{candidate}/",
            }
    return None


def print_instance_banner(url: str, opened: bool) -> None:
    """Console line when a second launch reuses the dashboard already running."""
    detail = "opened in browser" if opened else "browser left closed (--no-open)"
    print(
        f"ENAC-IT4R Harvester is already running at {url} \u2014 {detail}.",
        flush=True,
    )


def print_startup_banner(host: str, port: int) -> None:
    """Console banner: in the desktop build this window *is* the app shell.

    Closing it terminates the server, so the banner doubles as the stop hint and
    as a fallback when the browser does not come to the front.
    """
    print("", flush=True)
    print(
        f"ENAC-IT4R Harvester running at http://{host}:{port} "
        "\u2014 close this window to stop",
        flush=True,
    )
    print("", flush=True)


def build_parser() -> argparse.ArgumentParser:
    """Command line interface definition."""
    parser = argparse.ArgumentParser(
        prog="run.py",
        description=(
            "Harvest EPFL research outputs from Infoscience (DSpace 7) and the "
            "Zenodo EPFL community, then explore them in an EPFL-styled dashboard."
        ),
    )
    parser.add_argument("--host", default=config.HOST, help="bind address (default: %(default)s)")
    parser.add_argument("--port", type=int, default=config.PORT, help="HTTP port (default: %(default)s)")
    parser.add_argument("--open", action="store_true", help="open the dashboard in the default browser")
    parser.add_argument(
        "--no-open",
        dest="no_open",
        action="store_true",
        help="never open a browser (the packaged desktop build opens it by default)",
    )
    parser.add_argument(
        "--harvest",
        action="store_true",
        help="run a headless harvest, print a summary and exit",
    )
    parser.add_argument("--from", dest="date_from", default=None, help="window start (YYYY-MM-DD)")
    parser.add_argument("--to", dest="date_to", default=None, help="window end (YYYY-MM-DD)")
    parser.add_argument(
        "--days",
        type=int,
        default=7,
        help="window length when --from is omitted (default: %(default)s)",
    )
    parser.add_argument(
        "--type",
        dest="resource_filter",
        default=config.DEFAULT_RESOURCE_FILTER,
        choices=list(config.RESOURCE_FILTERS.keys()),
        help="resource type filter (default: %(default)s)",
    )
    return parser


def run_headless_harvest(args: argparse.Namespace) -> int:
    """Execute one harvest without starting the web server."""
    from backend.harvester import HarvestBusyError, execute_harvest, resolve_window

    try:
        start, end = resolve_window(args.date_from, args.date_to, args.days)
    except ValueError as exc:
        print(f"Invalid date window: {exc}", file=sys.stderr)
        return 2

    print(
        f"Harvesting {config.RESOURCE_FILTERS[args.resource_filter]['label']} "
        f"from {start.isoformat()} to {end.isoformat()} ..."
    )
    try:
        payload = execute_harvest(
            start.isoformat(), end.isoformat(), args.resource_filter, args.days
        )
    except HarvestBusyError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    counts = payload["counts"]
    sources = payload["sources"]
    print("")
    print(f"Window            : {payload['date_from']} -> {payload['date_to']}")
    print(f"Zenodo            : {sources['zenodo']['status']} ({sources['zenodo']['found']} records)")
    print(
        f"Infoscience       : {sources['infoscience']['status']} "
        f"({sources['infoscience']['found']} records)"
    )
    print(f"Merged by DOI     : {counts['merged']}")
    print(f"New / updated     : {counts['new']} / {counts['updated']}")
    print(f"Unchanged         : {counts['unchanged']}")
    print(f"Database total    : {counts['stored']}")
    print(f"JSON mirror       : {payload['mirror']['path']}")
    print(f"Duration          : {payload['duration_seconds']}s")
    return 0


def main(argv: list = None) -> int:
    """Program entry point."""
    args = build_parser().parse_args(argv)
    logger = configure_logging()
    set_console_title()

    try:
        import requests  # noqa: F401 - fail fast with a helpful message
    except ImportError:
        print(
            "Missing dependency 'requests'. Install the requirements first:\n"
            "    pip install -r requirements.txt",
            file=sys.stderr,
        )
        return 1

    if args.harvest:
        return run_headless_harvest(args)

    from backend.server import serve

    # Single instance: a second double-click re-opens the dashboard that is
    # already serving instead of starting a twin server on the next free port.
    running = find_running_instance(args.host, args.port)
    if running is not None:
        url = running["url"]
        opened = not args.no_open
        if opened:
            webbrowser.open(url)
        print_instance_banner(url, opened)
        return 0

    try:
        port = find_available_port(args.host, args.port)
    except RuntimeError as exc:
        logger.error("Cannot start the server: %s", exc)
        return 1
    if port != args.port:
        logger.warning("Port %d is already in use - using %d instead.", args.port, port)

    # Double-clicking the desktop build passes no flag at all, so the browser
    # opens unless --no-open is given; running from source keeps --open opt-in.
    if args.open or (config.is_frozen() and not args.no_open):
        url = f"http://{args.host}:{port}/"
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    print_startup_banner(args.host, port)
    try:
        serve(args.host, port)
    except OSError as exc:
        logger.error("Cannot start the server on %s:%d - %s", args.host, port, exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

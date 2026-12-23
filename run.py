#!/usr/bin/env python3
"""ENAC-IT4R Dataset & Repository Harvester - application entry point.

Usage
-----
    python run.py                                   # start the dashboard
    python run.py --port 9000 --open                # custom port, open browser
    python run.py --harvest --days 7                # headless 7-day harvest
    python run.py --harvest --from 2026-01-01 --to 2026-03-31 --type software
    python run.py --audit                           # record counters + overlap audit
    python run.py --orgunits                        # refresh the OrgUnit registry snapshot
    python run.py --orgunits --orgunits-from dump.json --orgunits-diff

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
import importlib.util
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
    parser.add_argument(
        "--audit",
        action="store_true",
        help="print the stored-row partition and the repository overlap audit, then exit",
    )
    parser.add_argument(
        "--orgunits",
        action="store_true",
        help="fetch the Infoscience OrgUnit registry, write data/orgunits.json and print the diff",
    )
    parser.add_argument(
        "--orgunits-diff",
        action="store_true",
        help="same fetch, but only print the diff against the stored snapshot",
    )
    parser.add_argument(
        "--orgunits-from",
        dest="orgunits_from",
        default=None,
        help="read the OrgUnits from a local JSON dump instead of the live endpoint",
    )
    parser.add_argument(
        "--orgunits-raw",
        dest="orgunits_raw",
        action="store_true",
        help="embed the complete raw metadata of every unit in the snapshot",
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


def run_audit() -> int:
    """Print the stored-row partition and the Zenodo/Infoscience overlap audit."""
    from backend.audit import overlap_report
    from backend.storage import get_storage

    report = overlap_report(get_storage().load_records())
    partition = report["partition"]
    print(f"Stored rows        : {partition['stored_total']}")
    print(f"  Zenodo only      : {partition['zenodo_only']}")
    print(f"  Infoscience only : {partition['infoscience_only']}")
    print(f"  Merged (both)    : {partition['merged_both']}")
    print(f"  Other / unknown  : {partition['other_or_unknown']}")
    print(f"Zenodo total       : {partition['zenodo_total']}")
    print(f"Infoscience total  : {partition['infoscience_total']}")
    print("")
    for name, detail in report["overlap"].items():
        print(f"Overlap by {name:<20}: {detail['count']}")
    print(f"Unverified candidates : {report['unverified_overlap_candidates']}")
    for side, detail in report["exclusive"].items():
        print("")
        print(f"Only in {side}: {detail['count']} {detail['reasons']}")
        for sample in detail["samples"]:
            label = sample["doi"] or sample["canonical_id"]
            print(f"  [{sample['reason']}] {label}  {sample['title'][:60]}")
    return 0


def print_orgunit_diff(report: dict) -> None:
    """Print one :func:`backend.orgunits.diff_snapshots` report."""
    print(
        f"Diff against snapshot of {report['previous_generated_at']} "
        f"({report['total_units']['before']} -> {report['total_units']['after']} units)"
    )
    for category in (
        "added",
        "removed",
        "renamed",
        "reparented",
        "status_changed",
        "metadata_modified",
    ):
        count = report["counts"][category]
        print(f"  {category:<18}: {count}")
        for sample in report["changes"][category]:
            unit = sample.get("unit") or sample
            label = unit.get("acronym") or unit.get("uuid")
            if "before" in sample:
                detail = " ".join(
                    f"{field}: {sample['before'][field]!r} -> {sample['after'][field]!r}"
                    for field in sample["before"]
                )
            else:
                detail = f"{sample.get('unit_type')} active={sample.get('active')}"
            print(f"    {label:<14} {detail}")


def run_orgunits(args: argparse.Namespace) -> int:
    """Build the local OrgUnit registry snapshot and report what changed."""
    from backend.orgunits import (
        build_snapshot,
        diff_snapshots,
        fetch_orgunit_objects,
        load_orgunit_objects,
        load_snapshot,
        write_snapshot,
    )

    if args.orgunits_from:
        objects = load_orgunit_objects(args.orgunits_from)
        source = {"kind": "local dump", "path": str(args.orgunits_from)}
        pages = None
    else:
        fetched = fetch_orgunit_objects()
        objects = fetched["objects"]
        source = {"kind": "live fetch"}
        pages = fetched["pages"]

    snapshot = build_snapshot(
        objects, include_raw=args.orgunits_raw, pages=pages, source=source
    )
    counts = snapshot["counts"]
    print(f"OrgUnits           : {snapshot['total_units']}")
    print(
        f"  active / inactive: {counts['active']['true']} / {counts['active']['false']}"
        f" ({counts['active']['unknown']} without the flag)"
    )
    print(
        "  by type          : "
        + ", ".join(f"{name} {total}" for name, total in counts["by_type"].items())
    )
    print(
        "  missing metadata : "
        + ", ".join(
            f"{field} {total}"
            for field, total in counts["missing"].items()
            if total
        )
    )
    print(
        f"  unresolved parent: {counts['unresolved_parents']}"
        f" ({counts['roots']} units without a resolved parent)"
    )

    previous = load_snapshot()
    if previous is None:
        print("No previous snapshot on disk: nothing to diff.")
    else:
        print("")
        print_orgunit_diff(diff_snapshots(previous, snapshot, samples=10))

    if args.orgunits_diff:
        print("")
        print("--orgunits-diff: snapshot not written.")
    else:
        target = write_snapshot(snapshot)
        print("")
        print(f"Snapshot written   : {target} ({snapshot['total_units']} units)")
    return 0


def main(argv: list = None) -> int:
    """Program entry point."""
    args = build_parser().parse_args(argv)
    stray = [
        flag
        for flag, used in (
            ("--orgunits-from", args.orgunits_from),
            ("--orgunits-raw", args.orgunits_raw),
        )
        if used
    ]
    if stray and not (args.orgunits or args.orgunits_diff):
        print(
            f"{' and '.join(stray)} only makes sense with --orgunits or --orgunits-diff:\n"
            "    python run.py --orgunits --orgunits-from dump.json",
            file=sys.stderr,
        )
        return 2

    logger = configure_logging()
    set_console_title()

    if args.audit:
        return run_audit()

    if args.orgunits or args.orgunits_diff:
        return run_orgunits(args)

    if importlib.util.find_spec("requests") is None:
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

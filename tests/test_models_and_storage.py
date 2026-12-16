"""Regression tests for the data model, SQLite persistence and the launcher.

The launcher class covers the packaging contract: frozen-mode path resolution,
the port fallback that lets the double-clickable desktop build start on a busy
machine, and the single-instance handshake that re-opens a running dashboard
instead of starting a twin server. The last two classes check the committed
``assets/`` icons, the favicon wiring, the PyInstaller recipe, the release
workflow and the absence of lint suppressions.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import run as launcher
import tasks as build_tasks
from backend import config
from backend import server as backend_server
from backend.config import MAX_RUNS_PER_SCOPE
from backend.models import (
    PUBLICATION_CLASS,
    HarvestRecord,
    build_file_summary,
    classify_resource_type,
    human_size,
    normalize_code_repo_url,
    normalize_doi,
    split_keywords,
)
from backend.storage import Storage
from run import (
    CONSOLE_TITLE,
    build_parser,
    find_available_port,
    find_running_instance,
    print_startup_banner,
    set_console_title,
)

#: ``\\x89PNG`` signature of every image embedded in ``assets/icon.*``.
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class _StatusHandler(BaseHTTPRequestHandler):
    """Minimal stand-in for the harvester's ``/api/status`` endpoint."""

    payload = b"{}"

    def _handle_get(self) -> None:
        if self.path != "/api/status":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)

    #: ``http.server`` looks the verb up as an attribute, so the handler stays
    #: lowercase and no pep8-naming suppression is needed.
    do_GET = _handle_get

    def log_message(self, *args) -> None:
        """Keep the test output clean."""


def start_status_server(payload: dict) -> tuple:
    """Serve *payload* as ``/api/status`` on a free loopback port."""
    body = json.dumps(payload).encode("utf-8")
    handler = type("_Handler", (_StatusHandler,), {"payload": body})
    server = ThreadingHTTPServer((config.HOST, 0), handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return server, server.server_address[1]


class ModelsTestCase(unittest.TestCase):
    """Pure functions shared by both scrapers and the storage layer."""

    def test_normalize_doi(self) -> None:
        self.assertEqual(
            normalize_doi("https://doi.org/10.5281/ZENODO.123"),
            "10.5281/zenodo.123",
        )
        self.assertEqual(
            normalize_doi("doi: 10.5281/zenodo.456."), "10.5281/zenodo.456"
        )
        self.assertEqual(
            normalize_doi("10.5075/epfl-thesis-1234"), "10.5075/epfl-thesis-1234"
        )
        self.assertEqual(normalize_doi("not a doi"), "")
        self.assertEqual(normalize_doi(None), "")

    def test_normalize_code_repo_url(self) -> None:
        self.assertEqual(
            normalize_code_repo_url("https://github.com/EPFL-ENAC/Harvester.git"),
            "https://github.com/EPFL-ENAC/Harvester",
        )
        self.assertEqual(
            normalize_code_repo_url("github.com/epfl-enac/harvester/tree/main/src"),
            "https://github.com/epfl-enac/harvester",
        )
        self.assertEqual(
            normalize_code_repo_url("www.github.com/epfl-enac/harvester/"),
            "https://github.com/epfl-enac/harvester",
        )
        self.assertEqual(
            normalize_code_repo_url(
                "https://gitlab.com/epfl-enac/group/sub/repo/-/tree/main"
            ),
            "https://gitlab.com/epfl-enac/group/sub/repo",
        )
        self.assertEqual(
            normalize_code_repo_url("https://gitlab.epfl.ch/enac/it4r/tools/repo.git"),
            "https://gitlab.epfl.ch/enac/it4r/tools/repo",
        )
        self.assertEqual(
            normalize_code_repo_url("https://epfl-enac.github.io/demo"), ""
        )
        self.assertEqual(
            normalize_code_repo_url("https://doi.org/10.5281/zenodo.1"), ""
        )
        self.assertEqual(
            normalize_code_repo_url("https://example.com/owner/repo"), ""
        )

    def test_split_keywords(self) -> None:
        self.assertEqual(
            split_keywords("EEG, BCI; neuroimaging"),
            ["EEG", "BCI", "neuroimaging"],
        )
        self.assertEqual(
            split_keywords({"subject": "spin waves, magnonics"}),
            ["spin waves", "magnonics"],
        )
        self.assertEqual(
            split_keywords([{"value": "a; b"}, "c, a", "", None]),
            ["a", "b", "c"],
        )
        self.assertEqual(split_keywords(None), [])

    def test_classify_resource_type(self) -> None:
        self.assertEqual(classify_resource_type("dataset"), "dataset")
        self.assertEqual(classify_resource_type("software::simulation"), "software")
        self.assertEqual(classify_resource_type("model"), "model")
        self.assertEqual(classify_resource_type("software paper"), "software")
        self.assertEqual(
            classify_resource_type("text::journal::journal-article"),
            PUBLICATION_CLASS,
        )
        self.assertEqual(classify_resource_type("student work"), PUBLICATION_CLASS)
        self.assertEqual(classify_resource_type("journal article"), PUBLICATION_CLASS)
        self.assertEqual(classify_resource_type("image"), "other")
        self.assertEqual(classify_resource_type(""), "other")

    def test_human_size(self) -> None:
        self.assertEqual(human_size(0), "0 B")
        self.assertEqual(human_size(3072), "3.0 KB")
        self.assertEqual(human_size(None), "")
        self.assertEqual(human_size("nope"), "")

    def test_build_file_summary_keeps_entries_and_urls(self) -> None:
        files = [
            {
                "key": "measurements.csv",
                "size": 2048,
                "links": {
                    "self": (
                        "https://zenodo.org/api/records/7/files/"
                        "measurements.csv/content"
                    )
                },
            },
            {"key": "archive.zip", "size": 1024, "links": {}},
        ]
        summary = build_file_summary(files, record_id=7)

        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["total_bytes"], 3072)
        self.assertEqual(summary["total_human"], "3.0 KB")
        self.assertEqual(summary["extensions"], [".csv", ".zip"])
        self.assertEqual(len(summary["entries"]), 2)
        self.assertEqual(
            summary["entries"][0]["url"],
            "https://zenodo.org/api/records/7/files/measurements.csv/content",
        )
        self.assertEqual(
            summary["entries"][1]["url"],
            "https://zenodo.org/api/records/7/files/archive.zip/content",
        )
        # The dict form returned by the Zenodo API behaves identically.
        self.assertEqual(build_file_summary({"entries": files}, 7), summary)

def _record(**overrides) -> HarvestRecord:
    """One deterministic record whose fields can be overridden per test."""
    values = {
        "canonical_id": "10.5281/zenodo.1",
        "source_id": "zenodo-1",
        "source": "zenodo",
        "source_keys": ["zenodo"],
        "resource_type": "dataset",
        "title": "A dataset with files",
        "abstract": "Short abstract.",
        "doi": "10.5281/zenodo.1",
        "publication_date": "2026-01-02",
        "keywords": ["EEG", "BCI"],
        "file_summary": {
            "count": 1,
            "total_bytes": 12,
            "total_human": "12 B",
            "extensions": [".csv"],
            "entries": [
                {
                    "key": "a.csv",
                    "size": 12,
                    "size_human": "12 B",
                    "ext": ".csv",
                    "url": "https://zenodo.org/api/records/1/files/a.csv/content",
                }
            ],
        },
    }
    values.update(overrides)
    return HarvestRecord(**values)


class StorageTestCase(unittest.TestCase):
    """Delta detection, merge preservation and run retention on a temp DB."""

    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.storage = Storage(
            db_path=root / "harvester.db", mirror_path=root / "dataset_cache.json"
        )

    def tearDown(self) -> None:
        self.storage.close()
        self.tempdir.cleanup()

    def test_upsert_detects_new_updated_unchanged(self) -> None:
        self.assertEqual(
            self.storage.upsert_records([_record()]),
            {"new": 1, "updated": 0, "unchanged": 0},
        )
        # A byte-identical record only refreshes last_seen.
        self.assertEqual(
            self.storage.upsert_records([_record()]),
            {"new": 0, "updated": 0, "unchanged": 1},
        )
        self.assertEqual(
            self.storage.upsert_records([_record(title="A renamed dataset")]),
            {"new": 0, "updated": 1, "unchanged": 0},
        )
        stored = self.storage.get_record("10.5281/zenodo.1")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["title"], "A renamed dataset")
        self.assertEqual(stored["sync_status"], "updated")

    def test_file_summary_dict_difference_marks_updated(self) -> None:
        self.storage.upsert_records([_record()])
        changed = _record()
        changed.file_summary["entries"].append(
            {
                "key": "b.zip",
                "size": 99,
                "size_human": "99 B",
                "ext": ".zip",
                "url": "https://zenodo.org/api/records/1/files/b.zip/content",
            }
        )
        counts = self.storage.upsert_records([changed])
        self.assertEqual(counts["updated"], 1)
        stored = self.storage.get_record("10.5281/zenodo.1")
        self.assertEqual(len(stored["file_summary"]["entries"]), 2)


    def test_update_file_summary_persists_and_mirrors(self) -> None:
        self.storage.upsert_records([_record()])
        summary = build_file_summary(
            [{"key": "fresh.csv", "size": 5, "links": {}}], record_id=1
        )
        self.storage.update_file_summary("10.5281/zenodo.1", summary)

        stored = self.storage.get_record("10.5281/zenodo.1")
        self.assertEqual(stored["file_summary"]["entries"][0]["key"], "fresh.csv")
        mirror = self.storage.mirror_path.read_text(encoding="utf-8")
        self.assertIn("fresh.csv", mirror)

    def test_superset_merge_is_preserved_on_partial_runs(self) -> None:
        merged = _record(
            source="merged",
            source_keys=["infoscience", "zenodo"],
            affiliations=["ENAC-IT4R"],
            parent_orgs=["ENAC"],
            unit_managers=["Prof. Example"],
            funding=["Open Research Data"],
            url="https://infoscience.epfl.ch/entities/publication/abc",
            created_date="2026-01-03",
        )
        self.storage.upsert_records([merged])

        # A later Zenodo-only snapshot carries no EPFL hierarchy and no files.
        zenodo_only = _record(
            source="zenodo",
            source_keys=["zenodo"],
            affiliations=[],
            parent_orgs=[],
            unit_managers=[],
            funding=[],
            url="",
            created_date="",
            file_summary={},
        )
        counts = self.storage.upsert_records([zenodo_only])
        self.assertEqual(counts["new"], 0)

        stored = self.storage.get_record("10.5281/zenodo.1")
        self.assertEqual(stored["source"], "merged")
        self.assertEqual(sorted(stored["source_keys"]), ["infoscience", "zenodo"])
        self.assertEqual(stored["affiliations"], ["ENAC-IT4R"])
        self.assertEqual(stored["parent_orgs"], ["ENAC"])
        self.assertEqual(stored["unit_managers"], ["Prof. Example"])
        self.assertEqual(stored["funding"], ["Open Research Data"])
        self.assertEqual(stored["created_date"], "2026-01-03")
        self.assertEqual(stored["file_summary"]["entries"][0]["key"], "a.csv")

    def test_harvest_runs_retention_per_scope(self) -> None:
        base = {
            "resource_type": "dataset",
            "date_from": "2026-01-01",
            "date_to": "2026-01-07",
            "new_count": 1,
        }
        for index in range(1, 4):
            self.storage.record_run(
                dict(base, run_at=f"2026-01-0{index}T00:00:00+00:00")
            )
        self.storage.record_run(
            {
                "run_at": "2026-01-04T00:00:00+00:00",
                "resource_type": "software",
                "date_from": "2026-01-01",
                "date_to": "2026-01-07",
                "new_count": 1,
            }
        )

        runs = self.storage.load_runs(limit=20)
        dataset_runs = [run for run in runs if run["resource_type"] == "dataset"]
        software_runs = [run for run in runs if run["resource_type"] == "software"]
        self.assertEqual(len(dataset_runs), MAX_RUNS_PER_SCOPE)
        self.assertEqual(len(software_runs), 1)
        # The two newest dataset runs survive, the oldest is pruned.
        self.assertEqual(
            sorted(run["run_at"] for run in dataset_runs),
            ["2026-01-02T00:00:00+00:00", "2026-01-03T00:00:00+00:00"],
        )


class DesktopLauncherTestCase(unittest.TestCase):
    """Frozen-mode paths and the port fallback of the desktop build."""

    def test_source_run_keeps_the_repository_layout(self) -> None:
        """``python run.py`` must behave exactly as before the packaging work."""
        self.assertFalse(config.is_frozen())
        self.assertEqual(config.bundle_dir(), config.BASE_DIR)
        self.assertEqual(config.frontend_dir(), config.BASE_DIR / "frontend")
        self.assertEqual(config.data_dir(), config.BASE_DIR / "data")
        self.assertEqual(config.FRONTEND_DIR, config.BASE_DIR / "frontend")
        self.assertEqual(config.DATA_DIR, config.BASE_DIR / "data")

    def test_is_frozen_reads_the_pyinstaller_flag(self) -> None:
        with mock.patch.object(sys, "frozen", True, create=True):
            self.assertTrue(config.is_frozen())
        self.assertFalse(config.is_frozen())

    def test_frozen_frontend_dir_points_into_the_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp)
            with mock.patch.object(sys, "frozen", True, create=True):
                with mock.patch.object(sys, "_MEIPASS", str(bundle), create=True):
                    self.assertEqual(config.bundle_dir().resolve(), bundle.resolve())
                    self.assertEqual(
                        config.frontend_dir().resolve(),
                        (bundle / "frontend").resolve(),
                    )

    def test_frozen_data_dir_prefers_a_portable_folder(self) -> None:
        """A ``data/`` folder next to the executable wins (pre-seeded demo)."""
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "app"
            (app / "data").mkdir(parents=True)
            with mock.patch.object(sys, "frozen", True, create=True):
                with mock.patch.object(
                    sys, "executable", str(app / "ENAC-IT4R-Harvester.exe")
                ):
                    self.assertEqual(
                        config.data_dir().resolve(), (app / "data").resolve()
                    )

    def test_frozen_data_dir_falls_back_to_the_user_folder(self) -> None:
        """Without a portable folder the app writes to ``~/.enac-it4r-harvester``."""
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "app"
            app.mkdir()
            home = Path(tmp) / "home"
            home.mkdir()
            with mock.patch.object(sys, "frozen", True, create=True):
                with mock.patch.object(
                    sys, "executable", str(app / "ENAC-IT4R-Harvester.exe")
                ):
                    with mock.patch.object(Path, "home", return_value=home):
                        self.assertEqual(
                            config.data_dir(),
                            home / config.USER_STATE_DIRNAME / "data",
                        )

    def test_find_available_port_keeps_a_free_preferred_port(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((config.HOST, 0))
            free_port = probe.getsockname()[1]
        self.assertEqual(find_available_port(config.HOST, free_port), free_port)

    def test_find_available_port_skips_an_occupied_port(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
            busy.bind((config.HOST, 0))
            busy.listen(1)
            occupied = busy.getsockname()[1]
            found = find_available_port(config.HOST, occupied, max_tries=5)
            # The chosen port must really be bindable while the other one listens.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check:
                check.bind((config.HOST, found))
        self.assertNotEqual(found, occupied)
        self.assertGreater(found, occupied)
        self.assertLess(found, occupied + 5)

    def test_find_available_port_gives_up_clearly(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
            busy.bind((config.HOST, 0))
            busy.listen(1)
            occupied = busy.getsockname()[1]
            with self.assertRaises(RuntimeError) as caught:
                find_available_port(config.HOST, occupied, max_tries=1)
        self.assertIn(str(occupied), str(caught.exception))

    def test_startup_banner_announces_the_actual_port(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            print_startup_banner("127.0.0.1", 8081)
        banner = output.getvalue()
        self.assertIn("ENAC-IT4R Harvester running at http://127.0.0.1:8081", banner)
        self.assertIn("close this window to stop", banner)

    def test_cli_keeps_the_flag_free_desktop_default(self) -> None:
        """No flag at all must stay valid: that is how the .exe/.app launches."""
        args = build_parser().parse_args([])
        self.assertEqual(args.port, config.PORT)
        self.assertFalse(args.open)
        self.assertFalse(args.no_open)
        self.assertTrue(build_parser().parse_args(["--no-open"]).no_open)

    def test_second_launch_reuses_the_running_instance(self) -> None:
        """A live dashboard is re-opened in the browser, never duplicated."""
        instance = {"pid": 4242, "port": 8095, "url": "http://127.0.0.1:8095/"}
        output = io.StringIO()
        with (
            mock.patch.object(launcher, "find_running_instance", return_value=instance),
            mock.patch.object(launcher, "find_available_port") as bind,
            mock.patch.object(launcher, "set_console_title"),
            mock.patch.object(launcher.webbrowser, "open") as opened,
            mock.patch("backend.server.serve") as serve,
            contextlib.redirect_stdout(output),
        ):
            code = launcher.main([])

        self.assertEqual(code, 0)
        opened.assert_called_once_with("http://127.0.0.1:8095/")
        serve.assert_not_called()
        bind.assert_not_called()
        banner = output.getvalue()
        self.assertIn("is already running at http://127.0.0.1:8095/", banner)
        self.assertIn("opened in browser", banner)

    def test_second_launch_honours_no_open(self) -> None:
        """``--no-open`` reuses the instance without launching a browser."""
        instance = {"pid": 4242, "port": 8095, "url": "http://127.0.0.1:8095/"}
        output = io.StringIO()
        with (
            mock.patch.object(launcher, "find_running_instance", return_value=instance),
            mock.patch.object(launcher, "find_available_port") as bind,
            mock.patch.object(launcher, "set_console_title"),
            mock.patch.object(launcher.webbrowser, "open") as opened,
            mock.patch("backend.server.serve") as serve,
            contextlib.redirect_stdout(output),
        ):
            code = launcher.main(["--no-open"])

        self.assertEqual(code, 0)
        opened.assert_not_called()
        serve.assert_not_called()
        bind.assert_not_called()
        self.assertIn("browser left closed (--no-open)", output.getvalue())

    def test_find_running_instance_reads_the_handshake_file(self) -> None:
        """``instance.json`` plus a live ``/api/status`` is enough - no port scan."""
        server, port = start_status_server(
            {"app": config.APP_NAME, "version": config.APP_VERSION}
        )
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        with tempfile.TemporaryDirectory() as tmp:
            record = Path(tmp) / "instance.json"
            record.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "port": port,
                        "url": f"http://{config.HOST}:{port}/",
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(config, "INSTANCE_PATH", record):
                found = find_running_instance(config.HOST, config.PORT)

        self.assertIsNotNone(found)
        self.assertEqual(found["port"], port)
        self.assertEqual(found["url"], f"http://{config.HOST}:{port}/")
        self.assertEqual(found["pid"], os.getpid())

    def test_find_running_instance_ignores_another_application(self) -> None:
        """Whatever else answers on the port is not reused: only this app counts."""
        server, port = start_status_server({"app": "Some Other Dashboard"})
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        with tempfile.TemporaryDirectory() as tmp:
            record = Path(tmp) / "instance.json"
            record.write_text(json.dumps({"pid": 1, "port": port}), encoding="utf-8")
            with mock.patch.object(config, "INSTANCE_PATH", record):
                # max_tries=0 disables the scan: only the handshake file is probed.
                found = find_running_instance(config.HOST, config.PORT, max_tries=0)

        self.assertIsNone(found)

    def test_instance_record_is_written_and_removed(self) -> None:
        """The handshake file belongs to one pid and is deleted on shutdown."""
        with tempfile.TemporaryDirectory() as tmp:
            record = Path(tmp) / "instance.json"
            with mock.patch.object(config, "INSTANCE_PATH", record):
                backend_server.write_instance_record("127.0.0.1", 8123)
                payload = json.loads(record.read_text(encoding="utf-8"))
                self.assertEqual(
                    payload,
                    {"pid": os.getpid(), "port": 8123, "url": "http://127.0.0.1:8123/"},
                )

                backend_server.remove_instance_record()
                self.assertFalse(record.exists())

                # A record left behind by another process must survive.
                record.write_text(json.dumps({"pid": os.getpid() + 1}), encoding="utf-8")
                backend_server.remove_instance_record()
                self.assertTrue(record.exists())

    def test_console_title_is_set_and_never_fatal(self) -> None:
        """Purely cosmetic on Windows, and a failed call never stops the server."""
        fake_os = mock.Mock()
        fake_os.name = "nt"
        fake_ctypes = mock.Mock()
        title_call = fake_ctypes.windll.kernel32.SetConsoleTitleW

        with mock.patch.object(launcher, "os", fake_os):
            with mock.patch.object(launcher, "ctypes", fake_ctypes):
                set_console_title()
                title_call.assert_called_once_with(CONSOLE_TITLE)

                title_call.side_effect = OSError("no console attached")
                set_console_title()  # swallowed

        fake_os.name = "posix"
        title_call.reset_mock()
        with mock.patch.object(launcher, "os", fake_os):
            with mock.patch.object(launcher, "ctypes", fake_ctypes):
                set_console_title()
        title_call.assert_not_called()


class DesktopPackagingTestCase(unittest.TestCase):
    """Committed icon assets, PyInstaller wiring and the release workflow."""

    def test_icon_ico_carries_every_windows_size(self) -> None:
        """PNG-in-ICO with all six standard sizes, 48 px included, offsets in bounds."""
        data = (config.BASE_DIR / "assets" / "icon.ico").read_bytes()

        self.assertTrue(data.startswith(b"\x00\x00\x01\x00"))
        count = struct.unpack("<H", data[4:6])[0]
        self.assertEqual(count, 6)

        sizes = []
        entries_end = 6 + 16 * count
        for index in range(count):
            entry = struct.unpack("<BBBBHHII", data[6 + 16 * index : 22 + 16 * index])
            width, height, _colours, _reserved, planes, depth, length, offset = entry
            sizes.append(width or 256)
            self.assertEqual(height or 256, sizes[-1])
            self.assertEqual(planes, 1)
            self.assertEqual(depth, 32)
            self.assertGreater(length, 0)
            self.assertGreaterEqual(offset, entries_end)
            self.assertLessEqual(offset + length, len(data))
            self.assertEqual(data[offset : offset + 8], PNG_SIGNATURE)

        self.assertEqual(sizes, [256, 128, 64, 48, 32, 16])
        # Explorer's large-icon view asks for 48 px and would otherwise fall back
        # to the default PyInstaller icon.
        self.assertIn(48, sizes)

    def test_icon_icns_carries_256_and_128_chunks(self) -> None:
        """Apple container: ``icns`` magic, exact length, ic08 + ic07 PNG chunks."""
        data = (config.BASE_DIR / "assets" / "icon.icns").read_bytes()

        self.assertTrue(data.startswith(b"icns"))
        self.assertEqual(struct.unpack(">I", data[4:8])[0], len(data))

        tags = []
        offset = 8
        while offset < len(data):
            tag = data[offset : offset + 4]
            length = struct.unpack(">I", data[offset + 4 : offset + 8])[0]
            self.assertGreater(length, 8)
            self.assertLessEqual(offset + length, len(data))
            self.assertEqual(data[offset + 8 : offset + 16], PNG_SIGNATURE)
            tags.append(tag)
            offset += length

        self.assertEqual(offset, len(data))
        self.assertEqual(tags, [b"ic08", b"ic07"])

    def test_spec_embeds_the_committed_icons(self) -> None:
        """The PyInstaller recipe points at the files checked into ``assets/``."""
        root = config.BASE_DIR
        self.assertTrue((root / "assets" / "icon.ico").is_file())
        self.assertTrue((root / "assets" / "icon.icns").is_file())

        spec = (root / "ENAC-IT4R-Harvester.spec").read_text(encoding="utf-8")
        self.assertIn('"assets" / "icon.ico"', spec)
        self.assertIn('"assets" / "icon.icns"', spec)
        self.assertIn("icon=_icon(ICON_ICO)", spec)
        self.assertIn("icon=_icon(ICON_ICNS)", spec)

    def test_spec_ships_the_assets_for_the_favicon(self) -> None:
        """The frozen build must contain ``assets/`` so ``/favicon.ico`` works."""
        spec = (config.BASE_DIR / "ENAC-IT4R-Harvester.spec").read_text(
            encoding="utf-8"
        )
        self.assertIn('(str(ROOT / "assets"), "assets")', spec)
        self.assertIn("runpy.run_path", spec)
        self.assertNotIn("noqa", spec)

    def test_index_html_declares_the_branded_favicon(self) -> None:
        """Inline SVG for any DPI plus the multi-size ICO served by the backend."""
        page = (config.BASE_DIR / "frontend" / "index.html").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,', page
        )
        self.assertIn('<link rel="icon" href="/favicon.ico" sizes="any">', page)
        self.assertIn("%23FF0000", page)  # EPFL crimson, percent-encoded
        # One badge background, eight rounded cells and the circular centre node.
        self.assertEqual(page.count("%3Crect%20x="), 8)
        self.assertEqual(page.count("%3Ccircle"), 1)

    def test_build_task_keeps_no_icon_generator(self) -> None:
        """The artwork is committed, so ``tasks.py`` stays task execution only."""
        for name in ("generate_app_icons", "_render_icon", "_ico", "_icns", "ICON_DIR"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(build_tasks, name))

    def test_release_workflow_matches_the_documented_pipeline(self) -> None:
        """Runner labels, artefact retention and GitHub Release."""
        workflow = (
            config.BASE_DIR / ".github" / "workflows" / "build-desktop.yml"
        ).read_text(encoding="utf-8")
        for needle in (
            "windows-2025",
            "macos-26",
            "retention-days: 30",
            "softprops/action-gh-release@v2",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, workflow)


class SourceHygieneTestCase(unittest.TestCase):
    """The codebase carries no lint suppressions at all."""

    def test_no_source_file_carries_a_noqa_comment(self) -> None:
        """``http.server`` verbs and the spec imports are structured, not silenced."""
        marker = "# no" + "qa"  # split so this module does not match itself
        root = config.BASE_DIR
        sources = [
            root / "run.py",
            root / "tasks.py",
            root / "ENAC-IT4R-Harvester.spec",
            *(root / "backend").rglob("*.py"),
            *(root / "tests").glob("*.py"),
        ]
        for path in sources:
            with self.subTest(source=path.relative_to(root).as_posix()):
                self.assertNotIn(marker, path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()


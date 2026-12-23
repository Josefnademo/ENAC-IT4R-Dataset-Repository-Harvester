"""Reconciliation tests for the dashboard's record counters and the overlap audit.

The dashboard renders two scopes side by side: the partition of the whole SQLite
store (``Database``) and the counts of the filtered view (``View``), each as
labelled source chips. These tests pin the contract that keeps both auditable:

* the partition is closed - the four buckets sum to ``stored_total`` and each
  per-source total counts the merged rows once - and it reads nothing but
  ``source_keys``, so an unknown or missing tag is never guessed;
* the overlap audit accepts only an identical normalized DOI as proof, reports
  Zenodo concept/version DOI pairs and bare title+year collisions as unverified
  candidates, and merges nothing;
* the JSON mirror carries the same partition the UI receives, and the offline
  ``node`` harness renders both scopes as named chips (Zenodo, Infoscience,
  Merged) with the inclusive totals and the snapshot time in a muted pill.
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import run as launcher
from backend import config
from backend import storage as storage_module
from backend.audit import overlap_report, source_partition
from backend.models import SOURCE_BUCKETS, HarvestRecord, source_bucket
from backend.storage import Storage

HARNESS = config.BASE_DIR / "tests" / "counter_harness.js"


def _stored(source_keys, canonical_id, **fields) -> dict:
    """A stored row as ``Storage.load_records()`` returns it."""
    row = {
        "canonical_id": canonical_id,
        "source_keys": list(source_keys),
        "doi": "",
        "title": "Untitled record",
        "publication_date": "2026-01-02",
        "url": "",
    }
    row.update(fields)
    return row


class SourceBucketTests(unittest.TestCase):
    """One row, one bucket: the partition can never hide or double a record."""

    def test_every_shape_has_exactly_one_bucket(self) -> None:
        cases = {
            ("zenodo",): "zenodo_only",
            ("infoscience",): "infoscience_only",
            ("zenodo", "infoscience"): "merged_both",
            ("infoscience", "zenodo"): "merged_both",
            (): "other_or_unknown",
            ("zenodo", "orcid"): "other_or_unknown",
            ("manual",): "other_or_unknown",
        }
        for keys, expected in cases.items():
            with self.subTest(keys=keys):
                self.assertEqual(
                    source_bucket({"source_keys": list(keys)}), expected
                )

    def test_missing_or_unusable_source_keys_are_not_guessed(self) -> None:
        """A row without provenance stays visible as unknown, never as Zenodo."""
        for row in ({}, {"source_keys": None}, {"source_keys": "zenodo"}):
            with self.subTest(row=row):
                self.assertEqual(source_bucket(row), "other_or_unknown")

    def test_non_string_tags_are_ignored(self) -> None:
        self.assertEqual(
            source_bucket({"source_keys": [None, 7, "zenodo"]}), "other_or_unknown"
        )

    def test_partition_is_closed_and_per_source_totals_include_merged(self) -> None:
        rows = [
            _stored(["zenodo"], "10.5281/zenodo.1"),
            _stored(["zenodo"], "10.5281/zenodo.2"),
            _stored(["infoscience"], "infoscience-20.500.14299/1"),
            _stored(["zenodo", "infoscience"], "10.5281/zenodo.3"),
            _stored([], "mystery-row"),
        ]
        partition = source_partition(rows)
        self.assertEqual(partition["stored_total"], 5)
        self.assertEqual(
            sum(partition[bucket] for bucket in SOURCE_BUCKETS), 5
        )
        self.assertEqual(partition["zenodo_only"], 2)
        self.assertEqual(partition["infoscience_only"], 1)
        self.assertEqual(partition["merged_both"], 1)
        self.assertEqual(partition["other_or_unknown"], 1)
        self.assertEqual(partition["zenodo_total"], 3)
        self.assertEqual(partition["infoscience_total"], 2)
        # The rows the UI counts inclusively must agree with the buckets.
        merged = [r for r in rows if source_bucket(r) == "merged_both"]
        self.assertEqual(
            partition["zenodo_total"],
            sum("zenodo" in r["source_keys"] for r in rows),
        )
        self.assertEqual(len(merged), 1)

    def test_empty_store_reports_zero_for_every_bucket(self) -> None:
        partition = source_partition([])
        self.assertEqual(partition["stored_total"], 0)
        for key in SOURCE_BUCKETS + ("zenodo_total", "infoscience_total"):
            self.assertEqual(partition[key], 0)


class OverlapAuditTests(unittest.TestCase):
    """What counts as proof of an overlap, and what stays a human question."""

    @staticmethod
    def _zenodo(number: int, **fields) -> dict:
        return _stored(
            ["zenodo"],
            f"10.5281/zenodo.{number}",
            doi=f"10.5281/zenodo.{number}",
            url=f"https://zenodo.org/records/{number}",
            **fields,
        )

    def test_identical_doi_is_the_only_proof(self) -> None:
        report = overlap_report(
            [
                self._zenodo(10, title="Shared dataset"),
                _stored(
                    ["infoscience"],
                    "10.5281/zenodo.10",
                    doi="10.5281/zenodo.10",
                    title="Shared dataset",
                    url="https://infoscience.epfl.ch/entities/publication/abc",
                ),
            ]
        )
        self.assertEqual(report["overlap"]["exact_doi"]["count"], 1)
        self.assertEqual(report["unverified_overlap_candidates"], 0)
        # Both rows stay where they are: an audit never merges.
        self.assertEqual(report["partition"]["zenodo_only"], 1)
        self.assertEqual(report["partition"]["infoscience_only"], 1)
        self.assertEqual(report["partition"]["merged_both"], 0)

    def test_concept_and_version_doi_is_an_unverified_candidate(self) -> None:
        """Infoscience often holds the concept DOI while Zenodo minted the version."""
        report = overlap_report(
            [
                self._zenodo(222, title="Solidipes", publication_date="2025-03-01"),
                _stored(
                    ["infoscience"],
                    "10.5281/zenodo.111",
                    doi="10.5281/zenodo.111",
                    title="Solidipes",
                    publication_date="2025-03-01",
                    url="https://infoscience.epfl.ch/entities/publication/xyz",
                ),
            ]
        )
        self.assertEqual(report["overlap"]["exact_doi"]["count"], 0)
        self.assertEqual(report["overlap"]["concept_version_doi"]["count"], 1)
        self.assertEqual(report["overlap"]["title_year"]["count"], 0)
        self.assertEqual(report["unverified_overlap_candidates"], 1)
        self.assertEqual(
            report["exclusive"]["zenodo_only"]["reasons"],
            {"concept_version_doi": 1},
        )

    def test_bare_title_year_collision_stays_a_collision(self) -> None:
        """A shared title without a shared Zenodo id justifies no conclusion."""
        report = overlap_report(
            [
                self._zenodo(
                    7299705, title="Flume experiment", publication_date="2023-05-04"
                ),
                _stored(
                    ["infoscience"],
                    "10.5075/epfl-pl-lch-297514",
                    doi="10.5075/epfl-pl-lch-297514",
                    title="Flume experiment",
                    publication_date="2023-05-04",
                    url="https://infoscience.epfl.ch/entities/publication/lch",
                ),
            ]
        )
        self.assertEqual(report["overlap"]["title_year"]["count"], 1)
        self.assertEqual(report["overlap"]["concept_version_doi"]["count"], 0)
        self.assertEqual(report["unverified_overlap_candidates"], 1)

    def test_handle_stored_twice_is_reported_as_a_duplicate(self) -> None:
        """One Infoscience record keyed by its handle and by its DOI: two rows."""
        url = "https://infoscience.epfl.ch/entities/publication/269639"
        report = overlap_report(
            [
                _stored(
                    ["infoscience"],
                    "infoscience-20.500.14299/269639",
                    title="Numerical data",
                    url=url,
                ),
                _stored(
                    ["infoscience"],
                    "10.5075/epfl-20.500.14299/269639",
                    doi="10.5075/epfl-20.500.14299/269639",
                    title="Numerical data",
                    url=url,
                ),
            ]
        )
        self.assertEqual(report["overlap"]["handle_uri"]["count"], 1)
        self.assertEqual(report["overlap"]["exact_doi"]["count"], 0)
        self.assertEqual(report["partition"]["infoscience_only"], 2)

    def test_rows_unique_to_one_repository_are_counted_as_such(self) -> None:
        report = overlap_report(
            [
                self._zenodo(1, title="Only here"),
                _stored(
                    ["infoscience"],
                    "infoscience-20.500.14299/2",
                    title="Handle keyed, no DOI",
                    url="https://infoscience.epfl.ch/entities/publication/2",
                ),
            ]
        )
        self.assertEqual(report["overlap"]["exact_doi"]["count"], 0)
        self.assertEqual(report["unverified_overlap_candidates"], 0)
        self.assertEqual(
            report["exclusive"]["zenodo_only"]["reasons"],
            {"unique_to_repository": 1},
        )
        # A row with no DOI cannot be compared with anything: say so.
        self.assertEqual(
            report["exclusive"]["infoscience_only"]["reasons"],
            {"missing_doi": 1},
        )

    def test_samples_are_capped(self) -> None:
        rows = [
            self._zenodo(index, title=f"Record {index}") for index in range(1, 6)
        ]
        report = overlap_report(rows, samples=2)
        self.assertEqual(len(report["exclusive"]["zenodo_only"]["samples"]), 2)
        self.assertEqual(report["exclusive"]["zenodo_only"]["count"], 5)


class MirrorPartitionTests(unittest.TestCase):
    """The JSON mirror must publish the very numbers the dashboard prints."""

    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.mirror_path = root / "dataset_cache.json"
        self.storage = Storage(
            db_path=root / "harvester.db", mirror_path=self.mirror_path
        )

    def tearDown(self) -> None:
        self.storage.close()
        self.tempdir.cleanup()

    def test_mirror_publishes_the_closed_partition(self) -> None:
        self.storage.upsert_records(
            [
                HarvestRecord(
                    canonical_id="10.5281/zenodo.1",
                    source="zenodo",
                    source_keys=["zenodo"],
                    title="Zenodo only",
                ),
                HarvestRecord(
                    canonical_id="infoscience-20.500.14299/9",
                    source="infoscience",
                    source_keys=["infoscience"],
                    title="Infoscience only",
                ),
                HarvestRecord(
                    canonical_id="10.5281/zenodo.2",
                    source="infoscience",
                    source_keys=["infoscience", "zenodo"],
                    title="Merged in both",
                ),
            ]
        )
        result = self.storage.export_json_mirror()
        payload = json.loads(self.mirror_path.read_text(encoding="utf-8"))
        partition = payload["source_partition"]
        self.assertEqual(result["source_partition"], partition)
        self.assertEqual(result["record_count"], 3)
        self.assertEqual(payload["record_count"], 3)
        self.assertEqual(partition["stored_total"], payload["record_count"])
        self.assertEqual(partition["stored_total"], len(payload["items"]))
        self.assertEqual(partition["zenodo_only"], 1)
        self.assertEqual(partition["infoscience_only"], 1)
        self.assertEqual(partition["merged_both"], 1)
        self.assertEqual(partition["other_or_unknown"], 0)
        self.assertEqual(partition["zenodo_total"], 2)
        self.assertEqual(partition["infoscience_total"], 2)
        self.assertEqual(
            sum(partition[bucket] for bucket in SOURCE_BUCKETS),
            partition["stored_total"],
        )


class AuditCliTests(unittest.TestCase):
    """``python run.py --audit`` reports the same numbers as the API, read-only."""

    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.storage = Storage(
            db_path=root / "harvester.db", mirror_path=root / "dataset_cache.json"
        )
        self.storage_patch = mock.patch.object(
            storage_module, "_default_storage", self.storage
        )
        self.storage_patch.start()

    def tearDown(self) -> None:
        self.storage_patch.stop()
        self.storage.close()
        self.tempdir.cleanup()

    def test_parser_accepts_the_audit_flag(self) -> None:
        self.assertTrue(launcher.build_parser().parse_args(["--audit"]).audit)

    def test_audit_prints_partition_and_overlap(self) -> None:
        self.storage.upsert_records(
            [
                HarvestRecord(
                    canonical_id="10.5281/zenodo.1",
                    source="zenodo",
                    source_keys=["zenodo"],
                    doi="10.5281/zenodo.1",
                    title="Zenodo only",
                ),
                HarvestRecord(
                    canonical_id="infoscience-20.500.14299/9",
                    source="infoscience",
                    source_keys=["infoscience"],
                    doi="10.5075/epfl-20.500.14299/9",
                    title="Infoscience only",
                ),
            ]
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(launcher.run_audit(), 0)
        output = buffer.getvalue()
        self.assertIn("Stored rows        : 2", output)
        self.assertIn("  Zenodo only      : 1", output)
        self.assertIn("  Infoscience only : 1", output)
        self.assertIn("  Other / unknown  : 0", output)
        self.assertIn("Overlap by exact_doi", output)
        self.assertIn("Unverified candidates : 0", output)


class ResultsBarMarkupTests(unittest.TestCase):
    """The static counter strip: named sources, no single-letter shorthand."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.page = (config.BASE_DIR / "frontend" / "index.html").read_text(
            encoding="utf-8"
        )

    def test_both_scopes_name_their_sources(self) -> None:
        self.assertIn('class="results-meta-group"', self.page)
        for scope in ("View", "Database"):
            self.assertIn(f'<span class="meta-scope">{scope}</span>', self.page)
        for label in ("Zenodo", "Infoscience", "Merged"):
            self.assertIn(f">{label} <b>0</b></span>", self.page)
        self.assertIn(
            '<span class="meta-note">0 Zenodo, 0 Infoscience incl. merged</span>',
            self.page,
        )

    def test_the_cryptic_abbreviations_are_gone(self) -> None:
        self.assertNotIn("0 Z &middot;", self.page)
        self.assertNotIn("totals Z", self.page)
        self.assertNotIn("Z = Zenodo-only", self.page)


class CounterHarnessTests(unittest.TestCase):
    """The dashboard's own counters, exercised offline in node."""

    def test_counter_harness_passes(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; the counter harness cannot run")
        result = subprocess.run(
            [node, str(HARNESS)],
            cwd=config.BASE_DIR,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("source counter guards: ok", result.stdout)


if __name__ == "__main__":
    unittest.main()

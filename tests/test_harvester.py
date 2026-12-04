"""Regression tests for the harvest orchestrator and the scrapers' shared helpers."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backend import harvester, scrapers
from backend.harvester import _funding_key, _merge_funding, _merge_pair
from backend.models import HarvestRecord
from backend.scrapers import FetchResult, _retry_after, infoscience, zenodo
from backend.storage import Storage

# One grant as each repository spells it: Infoscience keeps the plain programme
# title, Zenodo appends the acronym in parentheses and upper-cases the rest.
GRANT = "Fostering Open Science in Europe for Exascale Computing"
GRANT_ZENODO = "FOSTERING OPEN SCIENCE IN EUROPE FOR EXASCALE COMPUTING (EoCoE-III)"
OTHER_GRANT = "Swiss National Science Foundation 200021_188600"
DOI = "10.5281/zenodo.1"


class FundingMergeTestCase(unittest.TestCase):
    """One grant must produce one funding badge, never two of its spellings."""

    def test_acronym_suffix_collapses_to_one_badge(self) -> None:
        merged = _merge_funding([GRANT], [GRANT_ZENODO])
        self.assertEqual(merged, [GRANT])

    def test_infoscience_wording_wins_whichever_side_is_first(self) -> None:
        self.assertEqual(_merge_funding([GRANT_ZENODO], [GRANT]), [GRANT_ZENODO])

    def test_distinct_grants_are_preserved(self) -> None:
        merged = _merge_funding([GRANT], [GRANT_ZENODO, OTHER_GRANT])
        self.assertEqual(merged, [GRANT, OTHER_GRANT])
        self.assertEqual(len(merged), 2)

    def test_zenodo_funding_is_kept_when_infoscience_lists_none(self) -> None:
        self.assertEqual(_merge_funding([], [GRANT_ZENODO]), [GRANT_ZENODO])
        self.assertEqual(_merge_funding([], []), [])

    def test_funding_key_ignores_case_and_trailing_acronym(self) -> None:
        self.assertEqual(_funding_key(GRANT_ZENODO), _funding_key(GRANT))
        self.assertEqual(_funding_key(GRANT), GRANT.casefold())
        self.assertEqual(_funding_key("   "), "")

    def test_merged_record_exposes_a_single_badge_per_grant(self) -> None:
        infoscience = HarvestRecord(
            canonical_id=DOI,
            source_id="infoscience-1",
            title="Coastal sensor measurements",
            funding=[GRANT],
        )
        zenodo = HarvestRecord(
            canonical_id=DOI,
            source_id="zenodo-1",
            title="Coastal sensor measurements",
            funding=[GRANT_ZENODO, OTHER_GRANT],
        )
        merged = _merge_pair(infoscience, zenodo)
        self.assertEqual(merged.funding, [GRANT, OTHER_GRANT])


class SharedScraperHelperTestCase(unittest.TestCase):
    """``_retry_after()`` lives in the package so both scrapers share one reader."""

    def test_both_scrapers_use_the_shared_helper(self) -> None:
        # A scraper re-introducing a private copy is what this guards against:
        # a divergence would only surface the next time an upstream answers 429.
        self.assertIs(zenodo._retry_after, scrapers._retry_after)
        self.assertIs(infoscience._retry_after, scrapers._retry_after)

    def test_retry_after_reads_decimal_headers_and_defaults_to_zero(self) -> None:
        def response(headers):
            return SimpleNamespace(headers=headers)

        self.assertEqual(_retry_after(response({"Retry-After": "12"})), 12)
        self.assertEqual(_retry_after(response({"Retry-After": "6.5"})), 6)
        self.assertEqual(_retry_after(response({"Retry-After": "soon"})), 0)
        self.assertEqual(_retry_after(response({})), 0)


class MirrorLastRunTestCase(unittest.TestCase):
    """The mirrored ``last_run`` is the SQLite row, primary key included."""

    def test_mirror_last_run_carries_the_recorded_id(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)  # runs after storage.close() (LIFO)
        root = Path(tmp.name)
        storage = Storage(
            db_path=root / "harvester.db", mirror_path=root / "dataset_cache.json"
        )
        self.addCleanup(storage.close)
        today = date.today().isoformat()
        zenodo_result = FetchResult(
            source="zenodo",
            records=[
                HarvestRecord(
                    canonical_id=DOI,
                    source_id="zenodo-1",
                    source="zenodo",
                    source_keys=["zenodo"],
                    title="Coastal sensor measurements",
                    doi=DOI,
                    publication_date=today,
                    created_date=today,
                )
            ],
            total_available=1,
            pages_fetched=1,
        )
        empty_result = FetchResult(source="infoscience")
        with mock.patch.object(harvester, "get_storage", return_value=storage):
            with mock.patch.object(
                harvester, "fetch_zenodo_records", return_value=zenodo_result
            ), mock.patch.object(
                harvester, "fetch_infoscience_records", return_value=empty_result
            ):
                payload = harvester.execute_harvest(default_days=7)

        mirrored = json.loads(
            (root / "dataset_cache.json").read_text(encoding="utf-8")
        )
        row_id = storage.last_run()["id"]
        # ``harvester.execute_harvest()`` attaches the recorded id before the
        # mirror is written, so both artefacts agree on the same row.
        self.assertIsInstance(row_id, int)
        self.assertEqual(payload["run"]["id"], row_id)
        self.assertEqual(mirrored["last_run"]["id"], row_id)
        self.assertEqual(mirrored["record_count"], 1)


if __name__ == "__main__":
    unittest.main()

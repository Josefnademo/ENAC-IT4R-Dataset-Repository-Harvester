"""Regression tests for the harvest orchestrator and the scrapers' shared helpers."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backend import config, harvester, scrapers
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


class ZenodoPaginationTestCase(unittest.TestCase):
    """No page ceiling: the cursor follows ``links.next`` to the last page."""

    @staticmethod
    def _hit(record_id):
        return {"id": record_id, "metadata": {"title": f"Record {record_id}"}}

    @staticmethod
    def _response(status, headers=None, payload=None):
        response = mock.Mock()
        response.status_code = status
        response.headers = headers or {}
        response.text = ""
        response.json.return_value = payload if payload is not None else {}
        return response

    def _fetch(self, loader, date_from="2024-01-01", date_to="2024-01-31"):
        with mock.patch.object(
            zenodo, "_fetch_page", side_effect=loader
        ), mock.patch.object(zenodo.time, "sleep"):
            return zenodo.fetch_zenodo_records(date_from, date_to)

    def test_every_page_is_followed_without_a_page_cap(self) -> None:
        """65 pages (1 625 records) is far past the old 60-page ceiling."""
        total = 25 * 65

        def loader(_session, _query, page):
            start = (page - 1) * 25
            hits = [self._hit(index) for index in range(start, min(start + 25, total))]
            links = {"next": "https://zenodo.org/next"} if start + 25 < total else {}
            return {"hits": {"hits": hits, "total": total}, "links": links}, 20

        result = self._fetch(loader)
        self.assertEqual(result.status, scrapers.STATUS_OK)
        self.assertEqual(result.pages_fetched, 65)
        self.assertEqual(result.found, total)
        self.assertEqual(result.total_available, total)

    def test_a_window_above_the_hit_ceiling_is_split_by_date(self) -> None:
        """InvenioRDM exposes 10 000 hits per query: a wider window is bisected."""
        windows = []

        def loader(_session, query, page):
            match = re.search(r"created:\[(\S+) TO (\S+)\]", query)
            span = (match.group(1), match.group(2))
            windows.append(span)
            if span == ("2020-01-01", "2020-12-31"):
                # The parent window is only probed: its first page is discarded.
                return {
                    "hits": {"hits": [self._hit("probe")], "total": 12000},
                    "links": {"next": "https://zenodo.org/next"},
                }, 10
            hits = (
                [self._hit(f"{span[0]}-{index}") for index in range(25)]
                if page == 1
                else [self._hit(f"{span[0]}-late-{index}") for index in range(5)]
            )
            links = {"next": "https://zenodo.org/next"} if page == 1 else {}
            return {"hits": {"hits": hits, "total": 30}, "links": links}, 10

        result = self._fetch(loader, "2020-01-01", "2020-12-31")
        leaves = list(
            dict.fromkeys(
                span for span in windows if span != ("2020-01-01", "2020-12-31")
            )
        )
        self.assertEqual(len(leaves), 2)
        self.assertEqual(windows[0], ("2020-01-01", "2020-12-31"))
        # Disjoint halves covering the whole year, later half first.
        self.assertEqual(leaves[0][1], "2020-12-31")
        self.assertEqual(leaves[1][0], "2020-01-01")
        self.assertEqual(result.found, 60)
        self.assertEqual(result.pages_fetched, 4)
        self.assertEqual(result.total_available, 60)

    def test_a_single_day_above_the_ceiling_keeps_the_api_window(self) -> None:
        def loader(_session, _query, _page):
            hits = [self._hit(index) for index in range(25)]
            return {"hits": {"hits": hits, "total": 20000}, "links": {}}, 10

        result = self._fetch(loader, "2020-05-05", "2020-05-05")
        self.assertEqual(result.pages_fetched, 1)
        self.assertEqual(result.found, 25)


class ZenodoRateLimitTestCase(unittest.TestCase):
    """``Retry-After`` is waited out so a throttle never truncates the window."""

    @staticmethod
    def _response(status, headers=None, payload=None):
        response = mock.Mock()
        response.status_code = status
        response.headers = headers or {}
        response.text = ""
        response.json.return_value = payload if payload is not None else {}
        return response

    @staticmethod
    def _hit(record_id):
        return {"id": record_id, "metadata": {"title": f"Record {record_id}"}}

    def test_retry_after_is_honoured_before_retrying_the_same_page(self) -> None:
        session = mock.Mock()
        session.get.side_effect = [
            self._response(429, {"Retry-After": "7"}),
            self._response(200, {"X-RateLimit-Remaining": "12"}, {"hits": {"total": 0}}),
        ]
        with mock.patch.object(zenodo.time, "sleep") as sleep:
            payload, remaining = zenodo._fetch_page(session, "q", 3)
        self.assertEqual(payload["hits"]["total"], 0)
        self.assertEqual(remaining, 12)
        sleep.assert_called_once_with(7.0)
        self.assertEqual(session.get.call_count, 2)
        self.assertEqual(session.get.call_args.kwargs["params"]["page"], 3)

    def test_a_persistent_429_stops_after_the_retry_budget(self) -> None:
        session = mock.Mock()
        session.get.return_value = self._response(429, {"Retry-After": "2"})
        with mock.patch.object(zenodo.time, "sleep"):
            with self.assertRaises(zenodo._PageError) as ctx:
                zenodo._fetch_page(session, "q", 1)
        self.assertEqual(ctx.exception.status, scrapers.STATUS_RATE_LIMITED)
        self.assertEqual(ctx.exception.retry_after, 2)
        self.assertEqual(session.get.call_count, 1 + config.ZENODO_RATE_LIMIT_RETRIES)

    def test_a_429_mid_window_keeps_the_cursor_and_the_records(self) -> None:
        class FakeSession:
            def __init__(self, responses):
                self.headers = {}
                self._responses = list(responses)
                self.pages = []

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def get(self, _url, params=None, timeout=None):
                self.pages.append((params or {}).get("page"))
                return self._responses.pop(0)

        first = {
            "hits": {"hits": [self._hit(index) for index in range(25)], "total": 30},
            "links": {"next": "https://zenodo.org/next"},
        }
        second = {
            "hits": {"hits": [self._hit(index) for index in range(25, 30)], "total": 30},
            "links": {},
        }
        session = FakeSession(
            [
                self._response(200, {"X-RateLimit-Remaining": "20"}, first),
                self._response(429, {"Retry-After": "4"}),
                self._response(200, {"X-RateLimit-Remaining": "18"}, second),
            ]
        )
        with mock.patch.object(
            zenodo.requests, "Session", return_value=session
        ), mock.patch.object(zenodo.time, "sleep") as sleep:
            result = zenodo.fetch_zenodo_records("2024-01-01", "2024-01-31")
        self.assertEqual(result.status, scrapers.STATUS_OK)
        self.assertEqual(result.found, 30)
        self.assertEqual(result.pages_fetched, 2)
        self.assertEqual(session.pages, [1, 2, 2])
        self.assertIn(mock.call(config.ZENODO_DELAY_SECONDS), sleep.call_args_list)


class InfosciencePaginationTestCase(unittest.TestCase):
    """No page ceiling: DSpace ``totalPages`` alone ends the walk."""

    @staticmethod
    def _page(page, total_pages=5, total_elements=500):
        objects = [
            {
                "_embedded": {
                    "indexableObject": {"uuid": f"{page}-{index}", "metadata": {}}
                }
            }
            for index in range(100)
        ]
        payload = {
            "_embedded": {
                "searchResult": {
                    "page": {
                        "totalElements": total_elements,
                        "totalPages": total_pages,
                    },
                    "_embedded": {"objects": objects},
                }
            }
        }
        return payload, {
            "status": 200,
            "retry_after": 0,
            "error": "",
            "transport": "requests",
        }

    def test_every_page_is_followed_past_the_old_three_page_cap(self) -> None:
        with mock.patch.object(
            infoscience,
            "_request_page",
            side_effect=lambda _session, _params, page: self._page(page),
        ), mock.patch.object(infoscience.time, "sleep"):
            result = infoscience.fetch_infoscience_records("2024-01-01", "2024-01-31")
        self.assertEqual(result.status, scrapers.STATUS_OK)
        self.assertEqual(result.pages_fetched, 5)
        self.assertEqual(result.found, 500)
        self.assertEqual(result.total_available, 500)

    def test_a_diagnostic_page_limit_still_short_circuits(self) -> None:
        with mock.patch.object(
            infoscience,
            "_request_page",
            side_effect=lambda _session, _params, page: self._page(page),
        ), mock.patch.object(infoscience.time, "sleep"):
            result = infoscience.fetch_infoscience_records(
                "2024-01-01", "2024-01-31", max_pages=2
            )
        self.assertEqual(result.pages_fetched, 2)
        self.assertEqual(result.found, 200)


if __name__ == "__main__":
    unittest.main()

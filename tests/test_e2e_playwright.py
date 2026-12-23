"""Optional end-to-end test driven by Playwright (skipped when absent)."""

from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path
from typing import List
from unittest import mock

from backend import config
from backend import preview
from backend import storage as storage_module
from backend.models import HarvestRecord
from backend.server import create_server
from backend.storage import Storage

try:  # Playwright is an optional developer dependency, never a requirement.
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised whenever Playwright is absent
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

CSV_URL = "https://zenodo.org/api/records/1/files/a.csv"
CSV_PAYLOAD = b"name,value\nalpha,1\nbeta,2\n"

#: The dashboard serves both an inline SVG icon and ``GET /favicon.ico``, so the
#: tab icon must never surface as a console error; the hook stays in place for
#: any future host-specific noise.
IGNORED_CONSOLE_ERRORS = ()


def _record() -> HarvestRecord:
    """The single record rendered by the dashboard during the test.

    Both dates are *today*, so the record always falls inside the dashboard's
    default seven-day window: a hard-coded date would silently age out of it and
    the card would never render, whatever day the suite runs on.
    """
    today = date.today().isoformat()
    return HarvestRecord(
        canonical_id="10.5281/zenodo.1",
        source_id="zenodo-1",
        source="zenodo",
        source_keys=["zenodo"],
        resource_type="dataset",
        title="Coastal sensor measurements",
        abstract="A small dataset used by the end-to-end test.",
        doi="10.5281/zenodo.1",
        publication_date=today,
        created_date=today,
        keywords=["eeg", "sensors"],
        file_summary={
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
                    "url": CSV_URL,
                }
            ],
        },
    )


def _record_console_errors(errors: List[str]):
    """Return a ``console`` listener that keeps genuine errors only."""

    def listener(message) -> None:
        if message.type != "error":
            return
        if any(token in message.text for token in IGNORED_CONSOLE_ERRORS):
            return
        errors.append(message.text)

    return listener


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class DashboardE2ETests(unittest.TestCase):
    """Browser-level smoke test: cards, filtering, preview modal."""

    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.storage = Storage(
            db_path=root / "harvester.db", mirror_path=root / "dataset_cache.json"
        )
        self.storage.upsert_records([_record()])
        self.storage_patch = mock.patch.object(
            storage_module, "_default_storage", self.storage
        )
        self.storage_patch.start()
        # No registry snapshot: a fresh install has none, so the browser runs the
        # "unmapped" path whatever this machine happens to have in data/.
        self.orgunits_patch = mock.patch.object(
            config, "ORGUNIT_SNAPSHOT_PATH", root / "orgunits.json"
        )
        self.orgunits_patch.start()
        # The committed seed is a snapshot as well, so it is patched out too.
        self.orgseed_patch = mock.patch.object(
            config, "ORGUNIT_SEED_PATH", root / "seed" / "orgunits.json"
        )
        self.orgseed_patch.start()
        # The preview of a.csv renders from these bytes instead of the network.
        self.fetch_patch = mock.patch.object(
            preview, "_fetch_bytes", return_value=(CSV_PAYLOAD, False)
        )
        self.fetch_patch.start()
        self.server = create_server("127.0.0.1", 0)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.fetch_patch.stop()
        self.orgseed_patch.stop()
        self.orgunits_patch.stop()
        self.storage_patch.stop()
        self.storage.close()
        self.tempdir.cleanup()

    def test_cards_search_badges_and_preview_modal(self) -> None:
        console_errors: List[str] = []
        page_errors: List[str] = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            # The listeners are attached before the first navigation, so a failure
            # while the dashboard boots is caught too, not only the overlay ones.
            page.on("console", _record_console_errors(console_errors))
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            try:
                page.goto(self.base + "/", wait_until="load")
                page.wait_for_selector(".dataset-card")
                self.assertEqual(page.locator(".dataset-card").count(), 1)

                # Text search narrows the list and restores it when cleared.
                page.fill("#search-input", "no-such-record")
                page.wait_for_timeout(150)
                self.assertEqual(page.locator(".dataset-card").count(), 0)
                self.assertTrue(page.is_visible("#empty-state"))

                page.fill("#search-input", "")
                page.wait_for_timeout(150)
                self.assertEqual(page.locator(".dataset-card").count(), 1)

                # Badge filtering: clicking a keyword chip drives the search box.
                page.click(".keyword-chip")
                page.wait_for_timeout(150)
                self.assertEqual(page.locator("#search-input").input_value(), "eeg")
                self.assertEqual(page.locator(".dataset-card").count(), 1)

                # Preview overlay renders the CSV table from the mocked bytes.
                page.click("[data-preview-id]")
                page.wait_for_selector("#preview-modal:not([hidden])")
                page.wait_for_selector("#preview-body .preview-table")
                # ``text_content()`` reads the DOM, not the CSS-uppercased render.
                self.assertEqual(
                    page.locator("#preview-body th").nth(1).text_content(), "name"
                )

                # Profile view: one row per column, re-rendered from the same
                # cached payload (so no request, no new console output).
                page.click('#preview-body [data-table-view="profile"]')
                page.wait_for_selector("#preview-body .preview-profile-table")
                headers = page.locator(
                    "#preview-body .preview-profile-table thead th"
                )
                self.assertEqual(headers.count(), 5)
                self.assertEqual(headers.nth(0).text_content(), "Column")
                profile_rows = page.locator(
                    "#preview-body .preview-profile-table tbody tr"
                )
                self.assertEqual(profile_rows.count(), 2)
                self.assertEqual(
                    profile_rows.nth(1).locator("td").nth(1).text_content(),
                    "numeric",
                )

                # Chart view: inline SVG, no chart library, both axes titled.
                page.click('#preview-body [data-table-view="chart"]')
                page.wait_for_selector("#preview-body .preview-chart-svg")
                self.assertEqual(
                    page.locator("#preview-body .preview-chart-svg").count(), 1
                )
                self.assertGreaterEqual(
                    page.locator("#preview-body .preview-chart-line").count(), 1
                )
                self.assertEqual(
                    page.locator("#preview-body .preview-chart-title").count(), 2
                )
                # Only "value" is numeric, so it is the single Y candidate.
                self.assertEqual(page.locator("#preview-chart-y option").count(), 1)
                self.assertEqual(page.locator("#preview-chart-y").input_value(), "1")

                # Back on the Table tab, then Escape closes the overlay.
                page.locator("#preview-body [data-table-view]").first.click()
                page.wait_for_selector(
                    "#preview-body .preview-table:not(.preview-profile-table)"
                )
                page.keyboard.press("Escape")
                # ``state="hidden"`` : the selector still matches, the box is gone.
                page.wait_for_selector("#preview-modal", state="hidden")
                self.assertTrue(page.is_hidden("#preview-modal"))
            finally:
                browser.close()

        # Zero tolerance: an overlay that logs errors is broken even when it paints.
        self.assertEqual(console_errors, [])
        self.assertEqual(page_errors, [])

    def test_organisation_filters_report_unmapped_records(self) -> None:
        """Without a registry the panel says so and never hides the record."""
        console_errors: List[str] = []
        page_errors: List[str] = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            page.on("console", _record_console_errors(console_errors))
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            try:
                page.goto(self.base + "/", wait_until="load")
                page.wait_for_selector(".dataset-card")

                # The Organisation block is a native <details>, collapsed by
                # default, with an empty active count on its summary.
                org_block = page.locator("#org-filters")
                self.assertIsNone(org_block.get_attribute("open"))
                self.assertFalse(page.is_visible("#filter-faculty"))
                self.assertEqual(
                    page.locator("#org-active-count").text_content(), ""
                )
                page.click("#org-filters > summary")
                self.assertIsNotNone(org_block.get_attribute("open"))

                self.assertEqual(
                    page.locator("#filter-faculty option").first.text_content(), "All"
                )
                self.assertEqual(
                    page.locator("#filter-faculty option").nth(1).text_content(),
                    "External / Unmapped",
                )
                self.assertIn(
                    "No OrgUnit registry snapshot",
                    page.locator("#org-hint").text_content(),
                )

                # An unmapped row stays listed under the explicit option, and the
                # summary reports the active filter while the block is collapsed.
                page.select_option("#filter-faculty", "__unmapped__")
                page.wait_for_timeout(150)
                self.assertEqual(page.locator(".dataset-card").count(), 1)
                page.click("#org-filters > summary")
                self.assertIsNone(org_block.get_attribute("open"))
                self.assertEqual(
                    page.locator("#org-active-count").text_content(), "(1 active)"
                )

                # The card speaks of Labs, never of EPFL-only labs.
                labels = page.locator(".card-meta .meta-label").all_text_contents()
                self.assertIn("Labs", labels)
                self.assertNotIn("EPFL labs", labels)

                page.click("#org-filters > summary")
                page.select_option("#filter-faculty", "")
                page.wait_for_timeout(150)
                self.assertEqual(
                    page.locator("#org-active-count").text_content(), ""
                )
            finally:
                browser.close()

        self.assertEqual(console_errors, [])
        self.assertEqual(page_errors, [])


if __name__ == "__main__":
    unittest.main()


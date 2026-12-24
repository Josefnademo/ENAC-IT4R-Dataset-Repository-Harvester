"""Guards for the dashboard tooltip layer (``frontend/glossary.js``).

One glossary file, loaded before both controllers, feeds one custom popover:
``data-tip`` attributes in ``index.html`` are copied into ``data-tooltip`` at
startup, script-built markup calls ``uiTooltipAttr(uiTip(key))``, and a single
delegated ``#ui-tooltip`` box paints every hover and focus hint. No native
``title`` tooltip is left. These tests pin the static markup of that layer (the
``?`` panel, its search row, the popover hook) and run the offline node harness
that checks every entry and every reference.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import unittest

from backend import config

HARNESS = config.BASE_DIR / "tests" / "glossary_harness.js"
PAGE = config.BASE_DIR / "frontend" / "index.html"
APP_JS = config.BASE_DIR / "frontend" / "app.js"
PREVIEW_JS = config.BASE_DIR / "frontend" / "preview.js"
STYLES = config.BASE_DIR / "frontend" / "styles.css"
GLOSSARY = config.BASE_DIR / "frontend" / "glossary.js"

# The static controls that still carry a `data-tip` key in index.html.
STATIC_TIP_KEYS = (
    "filters.presetAll",
    "filters.dateFrom",
    "filters.dateTo",
    "filters.search",
    "filters.toggleEnac",
    "filters.toggleCode",
    "filters.toggleFunded",
    "filters.toggleSync",
    "filters.orgSummary",
    "actions.runHarvest",
    "actions.consoleLog",
    "metrics.metricLabs",
    "metrics.metricNew",
    "metrics.metricUpdated",
)


class GlossaryMarkupTests(unittest.TestCase):
    """The header `?` button and its read-only panel are plain native markup."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.page = PAGE.read_text(encoding="utf-8")
        cls.app = APP_JS.read_text(encoding="utf-8")
        cls.preview = PREVIEW_JS.read_text(encoding="utf-8")
        cls.styles = STYLES.read_text(encoding="utf-8")

    def test_the_header_offers_one_glossary_button(self) -> None:
        self.assertEqual(self.page.count('id="glossary-toggle"'), 1)
        self.assertIn('aria-controls="glossary-panel"', self.page)
        self.assertIn('aria-expanded="false"', self.page)

    def test_the_panel_starts_hidden_and_read_only(self) -> None:
        self.assertIn(
            '<section class="glossary-panel" id="glossary-panel" role="dialog"',
            self.page,
        )
        self.assertIn('aria-label="UI glossary" hidden>', self.page)
        self.assertIn(
            '<div class="glossary-body" id="glossary-body"></div>', self.page
        )

    def test_the_panel_offers_a_search_row_and_a_live_count(self) -> None:
        """A 50-term glossary is read through the search box, not by scrolling."""
        self.assertIn('id="glossary-search"', self.page)
        self.assertIn('aria-label="Search glossary terms"', self.page)
        self.assertIn('id="glossary-count"', self.page)
        self.assertIn('aria-live="polite"', self.page)
        self.assertIn('glossarySearch.addEventListener("input"', self.app)
        self.assertIn(".glossary-search-row", self.styles)
        self.assertIn(".glossary-entry", self.styles)
        self.assertIn(".glossary-empty", self.styles)

    def test_the_glossary_loads_before_both_controllers(self) -> None:
        glossary = self.page.index('<script src="glossary.js"></script>')
        self.assertLess(
            glossary, self.page.index('<script src="preview.js"></script>')
        )
        self.assertLess(glossary, self.page.index('<script src="app.js"></script>'))

    def test_both_controllers_read_the_one_glossary(self) -> None:
        self.assertIn('uiTip("viewer.canvas2d")', self.preview)
        self.assertIn('uiTip("viewer.threeDUnavailable")', self.preview)
        self.assertIn("applyUiGlossary(document)", self.app)
        self.assertIn("uiGlossaryPanelView(query)", self.app)

    def test_the_static_tooltips_are_data_tip_references(self) -> None:
        """The static controls point at the glossary through `data-tip`."""
        for key in STATIC_TIP_KEYS:
            with self.subTest(key=key):
                self.assertIn('data-tip="' + key + '"', self.page)

    def test_no_static_control_keeps_a_native_title(self) -> None:
        """A native `title` would paint a second, unstyled bubble."""
        self.assertNotIn('title="', self.page)
        self.assertNotIn('title="', self.app)
        self.assertEqual(
            len(re.findall(r'title="', self.preview)),
            1,
            "only the preview iframe keeps a title, for screen readers",
        )


class TooltipPopoverTests(unittest.TestCase):
    """One floating box, styled by the stylesheet, driven by `data-tooltip`."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = APP_JS.read_text(encoding="utf-8")
        cls.preview = PREVIEW_JS.read_text(encoding="utf-8")
        cls.styles = STYLES.read_text(encoding="utf-8")

    def test_the_page_starts_the_popover_and_the_data_tip_pass(self) -> None:
        self.assertIn("uiTooltipInit();", self.app)
        self.assertIn("applyUiGlossary(document);", self.app)
        self.assertIn("uiTooltipAttr(uiTip(", self.app)
        self.assertIn("uiTooltipAttr(PREVIEW_CANVAS_NOTE_TITLE)", self.preview)

    def test_the_search_says_so_when_nothing_matches(self) -> None:
        """A narrowed list never goes silently blank."""
        self.assertIn("No matching terms", self.app)
        self.assertIn("No matching terms", GLOSSARY.read_text(encoding="utf-8"))

    def test_the_popover_is_one_shared_box(self) -> None:
        self.assertIn("#ui-tooltip {", self.styles)
        self.assertIn('#ui-tooltip[data-placement="below"]', self.styles)
        self.assertIn("#ui-tooltip.is-visible", self.styles)
        self.assertEqual(
            self.app.count("ui-tooltip"), 0,
            "app.js never builds a tooltip box of its own",
        )
        self.assertEqual(self.preview.count("ui-tooltip"), 0)


class GlossaryHarnessTests(unittest.TestCase):
    """Every entry and every reference, exercised offline in node."""

    def test_glossary_harness_passes(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; the glossary harness cannot run")
        result = subprocess.run(
            [node, str(HARNESS)],
            cwd=config.BASE_DIR,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("ui glossary guards: ok", result.stdout)


if __name__ == "__main__":
    unittest.main()

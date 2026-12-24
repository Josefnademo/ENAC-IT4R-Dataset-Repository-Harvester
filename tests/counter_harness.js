/* Offline guard test for the dashboard's record counters (frontend/app.js).
 *
 * Run by tests/test_source_counters.py (``node tests/counter_harness.js``): no
 * browser, no network. The controller is evaluated in a ``vm`` context whose
 * ``document`` never becomes ready, so only its definitions run; the partition
 * helpers and ``renderResultsBar()`` are then driven directly. The case guarded
 * here is the reported one: a one-row filtered view must never be rendered next
 * to a whole-database count on one line, and both scope lines must name their
 * sources (`Zenodo`, `Infoscience`, `Merged`) instead of single letters while
 * keeping the partition closed (the `unknown` bucket only when non-zero).
 */

"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SOURCE = fs.readFileSync(
  path.join(__dirname, "..", "frontend", "app.js"),
  "utf8"
);
/* index.html loads the tooltip glossary before app.js: the controller reads
   its tooltip strings through uiTip(), so the sandbox mirrors that order. */
const GLOSSARY = fs.readFileSync(
  path.join(__dirname, "..", "frontend", "glossary.js"),
  "utf8"
);

function createPage() {
  const sandbox = {
    console,
    document: { readyState: "loading", addEventListener() {} }
  };
  vm.createContext(sandbox);
  vm.runInContext(GLOSSARY, sandbox, { filename: "frontend/glossary.js" });
  vm.runInContext(SOURCE, sandbox, { filename: "frontend/app.js" });
  const element = () => ({ textContent: "", innerHTML: "" });
  sandbox.els = {
    resultCount: element(),
    windowLabel: element(),
    viewMeta: element(),
    dbMeta: element()
  };
  sandbox.state.windowMode = "7d";
  sandbox.state.dateFrom = "2026-12-15";
  sandbox.state.dateTo = "2026-12-21";
  return sandbox;
}

/* The rendered strip as plain text: the tags only carry the dots and spacing. */
function textOf(html) {
  return html.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim();
}

/* Six stored rows: one of each repository shape, three with no trusted tag. */
const ROWS = [
  { source_keys: ["zenodo"] },
  { source_keys: ["infoscience"] },
  { source_keys: ["infoscience", "zenodo"] },
  { source_keys: [] },
  { source_keys: null },
  { source_keys: ["zenodo", "orcid"] }
];

function partitionOfRows() {
  const page = createPage();
  const counts = page.partitionOf(ROWS);
  assert.strictEqual(counts.stored_total, ROWS.length);
  assert.strictEqual(counts.zenodo_only, 1);
  assert.strictEqual(counts.infoscience_only, 1);
  assert.strictEqual(counts.merged_both, 1);
  assert.strictEqual(counts.other_or_unknown, 3, "no tag is never a guess");
  assert.strictEqual(counts.zenodo_total, counts.zenodo_only + counts.merged_both);
  assert.strictEqual(
    counts.infoscience_total,
    counts.infoscience_only + counts.merged_both
  );
  const closed =
    counts.zenodo_only +
    counts.infoscience_only +
    counts.merged_both +
    counts.other_or_unknown;
  assert.strictEqual(closed, counts.stored_total, "the partition stays closed");
}

function filteredViewAgainstFullDatabase() {
  const page = createPage();
  page.state.generatedAt = "2026-12-21T09:12:34+00:00";
  page.state.items = ROWS;
  /* The partition of the verified 770-row snapshot: the three buckets sum to
     stored_total and each per-source total counts the merged rows once. */
  page.state.partition = {
    stored_total: 770,
    zenodo_only: 254,
    infoscience_only: 318,
    merged_both: 198,
    other_or_unknown: 0,
    zenodo_total: 452,
    infoscience_total: 516
  };

  /* The 7-day dataset view holds a single Zenodo-only row. */
  page.renderResultsBar([{ source_keys: ["zenodo"] }]);

  assert.strictEqual(page.els.resultCount.textContent, "1");
  assert.strictEqual(page.els.windowLabel.textContent, "Last 7 days \u00b7 2026-12-15 \u2192 2026-12-21");
  /* The filtered view names its sources: no single-letter abbreviation. */
  const view = textOf(page.els.viewMeta.innerHTML);
  assert.strictEqual(view, "View Zenodo 1 Infoscience 0 Merged 0");
  assert.ok(!/\b[ZI]\b/.test(view), "no Z / I shorthand");

  /* The database line: stored total, the same chips, the inclusive totals, then
     the snapshot time behind a divider in a muted pill. */
  const html = page.els.dbMeta.innerHTML;
  assert.strictEqual(
    textOf(html),
    "Database 770 stored Zenodo 254 Infoscience 318 Merged 198 " +
      "452 Zenodo, 516 Infoscience incl. merged 2026-12-21 09:12 UTC"
  );
  assert.ok(
    html.includes(
      'class="meta-note tip-mark" data-tooltip="Merged rows count in both ' +
        'sources: 254 Zenodo-only + 318 Infoscience-only + 198 merged = ' +
        '770 stored."'
    ),
    "the totals tooltip explains the arithmetic"
  );
  /* Every counter chip names what it counts: exclusive bucket plus source. */
  assert.ok(
    page.els.viewMeta.innerHTML.includes(
      'class="meta-chip" data-tooltip="Zenodo-only rows in the current view ' +
        '(no Infoscience twin)."'
    ),
    "the view chip explains its exclusive bucket"
  );
  assert.ok(
    html.includes(
      'class="meta-total tip-mark" data-tooltip="All saved records: ' +
        'Zenodo-only + Infoscience-only + merged."'
    ),
    "the stored total names its source"
  );
  /* The custom popover is the only tooltip left: no native title anywhere. */
  assert.ok(!/title=/.test(html + page.els.viewMeta.innerHTML),
    "the counters carry data-tooltip, not a native title");
  assert.ok(html.includes('class="meta-divider"'));
  assert.ok(html.includes('class="meta-pill"'));
  assert.ok(
    page.els.viewMeta.innerHTML.includes('class="meta-dot is-zenodo"'),
    "a chip carries its source dot"
  );
}

function databasePartitionFallback() {
  const page = createPage();
  page.state.items = ROWS;
  page.state.partition = null;
  page.renderResultsBar(ROWS);
  /* The unknown bucket only appears when it is not empty, on both lines. */
  assert.strictEqual(
    textOf(page.els.viewMeta.innerHTML),
    "View Zenodo 1 Infoscience 1 Merged 1 Unknown 3"
  );
  assert.strictEqual(
    textOf(page.els.dbMeta.innerHTML),
    "Database 6 stored Zenodo 1 Infoscience 1 Merged 1 Unknown 3 " +
      "2 Zenodo, 2 Infoscience incl. merged"
  );
  /* Without a snapshot time there is no divider and no pill. */
  assert.ok(!page.els.dbMeta.innerHTML.includes('class="meta-pill"'));
}

function snapshotTimestamps() {
  const page = createPage();
  assert.strictEqual(
    page.formatTimestamp("2026-12-21T09:12:34+00:00"),
    "2026-12-21 09:12 UTC"
  );
  assert.strictEqual(
    page.formatTimestamp("2026-12-21T11:12:34+02:00"),
    "2026-12-21 09:12 UTC",
    "an offset timestamp is shown in UTC, never as a bare local hour"
  );
  assert.strictEqual(page.formatTimestamp(""), "");
  assert.strictEqual(page.formatTimestamp("2026-12-21"), "2026-12-21 00:00 UTC");
  assert.strictEqual(page.formatTimestamp("not a date"), "not a date");
}

partitionOfRows();
filteredViewAgainstFullDatabase();
databasePartitionFallback();
snapshotTimestamps();
console.log("source counter guards: ok");

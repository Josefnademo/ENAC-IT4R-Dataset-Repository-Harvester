/* Offline guard test for the dashboard's record counters (frontend/app.js).
 *
 * Run by tests/test_source_counters.py (``node tests/counter_harness.js``): no
 * browser, no network. The controller is evaluated in a ``vm`` context whose
 * ``document`` never becomes ready, so only its definitions run; the partition
 * helpers and ``renderResultsBar()`` are then driven directly. The case guarded
 * here is the reported one: a one-row filtered view must never be rendered next
 * to a whole-database count on one line, and the compact `View:` / `DB:` lines
 * must keep the partition closed (the `unknown` bucket only when non-zero).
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

function createPage() {
  const sandbox = {
    console,
    document: { readyState: "loading", addEventListener() {} }
  };
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox, { filename: "frontend/app.js" });
  const element = () => ({ textContent: "" });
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
  assert.strictEqual(
    page.els.viewMeta.textContent,
    "View: 1 Z \u00b7 0 I \u00b7 0 merged"
  );
  assert.strictEqual(
    page.els.dbMeta.textContent,
    "DB: 770 (254 Z \u00b7 318 I \u00b7 198 merged) \u00b7 totals Z 452 / I 516 \u00b7 " +
      "2026-12-21 09:12 UTC"
  );
}

function databasePartitionFallback() {
  const page = createPage();
  page.state.items = ROWS;
  page.state.partition = null;
  page.renderResultsBar(ROWS);
  /* The unknown bucket only appears when it is not empty, on both lines. */
  assert.strictEqual(
    page.els.viewMeta.textContent,
    "View: 1 Z \u00b7 1 I \u00b7 1 merged \u00b7 3 unknown"
  );
  assert.strictEqual(
    page.els.dbMeta.textContent,
    "DB: 6 (1 Z \u00b7 1 I \u00b7 1 merged \u00b7 3 unknown) \u00b7 totals Z 2 / I 2"
  );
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

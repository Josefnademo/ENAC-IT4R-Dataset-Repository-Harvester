/* Offline guard test for the dashboard's organisational filters (frontend/app.js).
 *
 * Run by tests/test_orgunits.py (``node tests/orgfilter_harness.js``): no
 * browser, no network. The controller is evaluated in a ``vm`` context whose
 * ``document`` never becomes ready, so only its definitions run; the filters,
 * the option builder and one rendered card are then driven directly. The cases
 * guarded here are the reported ones: a unit filter must keep the Zenodo rows
 * it should keep (the old "ENAC Units Only" toggle dropped every Zenodo row),
 * and an unmapped row must stay selectable instead of vanishing.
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
  const select = () => ({ innerHTML: "", value: "", addEventListener() {} });
  const element = () => ({ textContent: "" });
  sandbox.renderPreviewTrigger = function () {
    return "";
  };
  sandbox.els = {
    orgFaculty: select(),
    orgInstitute: select(),
    orgUnit: select(),
    orgUnitType: select(),
    orgUnitStatus: select(),
    orgHint: element(),
    orgActiveCount: { textContent: "", hidden: true },
    metricRecords: element(),
    metricLabs: element(),
    metricNew: element(),
    metricUpdated: element(),
    metricsHint: element()
  };
  sandbox.state.windowMode = "all";
  sandbox.state.dateFrom = "";
  sandbox.state.dateTo = "";
  sandbox.state.activeFilter = "all";
  return sandbox;
}

const MACE = {
  uuid: "mace",
  acronym: "MACE",
  name: "Microbiome Adaptation to the Changing Environment",
  unit_type: "LABO",
  active: true,
  faculty: "ENAC",
  institute: "IIE",
  path: ["EPFL", "ENAC", "IIE", "MACE"],
  match_method: "exact"
};
const DHLAB = {
  uuid: "dhlab",
  acronym: "DHLAB",
  name: "Digital Humanities Laboratory",
  unit_type: "LABO",
  active: true,
  faculty: "IC",
  institute: "IINFCOM",
  path: ["EPFL", "IC", "IINFCOM", "DHLAB"],
  match_method: "linked_infoscience"
};
const CLOSED = {
  uuid: "closed",
  acronym: "OLD",
  name: "Closed laboratory",
  unit_type: null,
  active: false,
  faculty: "ENAC",
  institute: null,
  path: ["EPFL", "ENAC", "OLD"],
  match_method: "exact"
};

/* One row per repository shape, plus a mapped-but-closed unit and an
   unmapped (foreign) Zenodo row. */
const RECORDS = [
  {
    canonical_id: "10.5281/zenodo.1",
    title: "Zenodo only, mapped to an ENAC lab",
    source_keys: ["zenodo"],
    affiliations: ["MACE"],
    resource_class: "dataset",
    window_date: "2026-12-20",
    orgunit_matches: [MACE],
    match_method: "exact",
    orgunit_uuid: "mace"
  },
  {
    canonical_id: "infoscience-20.500.14299/2",
    title: "Infoscience only",
    source_keys: ["infoscience"],
    affiliations: ["DHLAB"],
    resource_class: "dataset",
    window_date: "2026-12-20",
    orgunit_matches: [DHLAB],
    match_method: "linked_infoscience",
    orgunit_uuid: "dhlab"
  },
  {
    canonical_id: "10.5281/zenodo.3",
    title: "Merged row",
    source_keys: ["infoscience", "zenodo"],
    affiliations: ["MACE", "DHLAB"],
    resource_class: "dataset",
    window_date: "2026-12-20",
    orgunit_matches: [MACE, DHLAB],
    match_method: "linked_infoscience",
    orgunit_uuid: "mace"
  },
  {
    canonical_id: "10.5281/zenodo.4",
    title: "Zenodo only, closed unit",
    source_keys: ["zenodo"],
    affiliations: ["OLD"],
    resource_class: "dataset",
    window_date: "2026-12-20",
    orgunit_matches: [CLOSED],
    match_method: "exact",
    orgunit_uuid: "closed"
  },
  {
    canonical_id: "10.5281/zenodo.5",
    title: "Zenodo only, foreign affiliation",
    source_keys: ["zenodo"],
    affiliations: ["ETH Zurich"],
    resource_class: "dataset",
    window_date: "2026-12-20",
    orgunit_matches: [],
    match_method: "unmapped",
    orgunit_uuid: null
  }
];

function pageWithRecords() {
  const page = createPage();
  page.state.items = RECORDS.map((row) => page.prepareItem(row));
  return page;
}

function ids(page) {
  return page.filterItems().map((item) => item.canonical_id).sort();
}

function countersCoverEveryRepository() {
  const page = pageWithRecords();
  assert.strictEqual(ids(page).length, 5, "no filter shows every stored row");

  /* No Source select: the results-bar counters carry the repository split. */
  assert.strictEqual(page.state.org.source, undefined);

  const partition = page.partitionOf(page.state.items);
  assert.strictEqual(partition.zenodo_total, 4);
  assert.strictEqual(partition.infoscience_total, 2);
  assert.strictEqual(partition.merged_both, 1);
}

function unitFiltersApplyToEveryRepository() {
  const page = pageWithRecords();

  page.state.org.faculty = "ENAC";
  assert.deepStrictEqual(ids(page), [
    "10.5281/zenodo.1",
    "10.5281/zenodo.3",
    "10.5281/zenodo.4"
  ]);

  page.state.org.faculty = "IC";
  assert.deepStrictEqual(ids(page), [
    "10.5281/zenodo.3",
    "infoscience-20.500.14299/2"
  ]);

  page.state.org.faculty = "";
  page.state.org.unit = "DHLAB";
  assert.deepStrictEqual(ids(page), [
    "10.5281/zenodo.3",
    "infoscience-20.500.14299/2"
  ]);

  page.state.org.unit = "";
  page.state.org.unitStatus = "inactive";
  assert.deepStrictEqual(ids(page), ["10.5281/zenodo.4"]);

  page.state.org.unitStatus = "active";
  assert.strictEqual(ids(page).length, 3);  // the closed and unmapped rows drop out

  page.state.org.unitStatus = "";
  page.state.org.unitType = "LABO";
  assert.strictEqual(ids(page).length, 3);  // the closed unit reports no type
  page.state.org.unitType = page.ORG_NONE;
  assert.deepStrictEqual(ids(page), ["10.5281/zenodo.4"]);

  page.state.org.unitType = "";
  page.state.org.institute = page.ORG_NONE;
  assert.deepStrictEqual(ids(page), ["10.5281/zenodo.4"]);
}

function unmappedRowsStaySelectable() {
  const page = pageWithRecords();
  page.state.org.faculty = page.ORG_UNMAPPED;
  assert.deepStrictEqual(ids(page), ["10.5281/zenodo.5"]);
  page.state.org.faculty = "";
  page.state.org.unit = page.ORG_UNMAPPED;
  assert.deepStrictEqual(ids(page), ["10.5281/zenodo.5"]);
  /* An unmapped row is never hidden by a unit filter either: it is excluded
     only because it does not belong to that unit. */
  page.state.org.unit = "MACE";
  assert.deepStrictEqual(ids(page), ["10.5281/zenodo.1", "10.5281/zenodo.3"]);
}

function enacToggleCountsZenodoRowsOfEnacUnits() {
  const page = pageWithRecords();
  page.state.toggles.enac = true;
  assert.deepStrictEqual(ids(page), [
    "10.5281/zenodo.1",
    "10.5281/zenodo.3",
    "10.5281/zenodo.4"
  ]);
  const foreign = page.state.items.find(
    (item) => item.canonical_id === "10.5281/zenodo.5"
  );
  assert.strictEqual(page.hasEnacUnit(foreign), false);
  /* Without a registry match the stored parent orgs still answer. */
  assert.strictEqual(
    page.hasEnacUnit({ orgunit_matches: [], parent_orgs: ["EPFL", "ENAC"] }),
    true
  );
}

function optionsExposeExternalAndReportedGaps() {
  const page = pageWithRecords();
  const options = page.orgOptions();
  assert.deepStrictEqual(
    Array.from(options.faculty.values), ["ENAC", "IC"]);
  assert.strictEqual(options.faculty.hasUnmapped, true);
  assert.strictEqual(options.faculty.hasNone, false);

  assert.deepStrictEqual(
    Array.from(options.institute.values), ["IIE", "IINFCOM"]);
  assert.strictEqual(options.institute.hasNone, true, "a unit can have no institute");

  assert.deepStrictEqual(Array.from(options.unitType.values), ["LABO"]);
  assert.strictEqual(options.unitType.hasNone, true, "dc.type can be absent");
  assert.deepStrictEqual(
    Array.from(options.unitStatus.values), ["active", "inactive"]);

  page.renderOrgFilters();
  const html = page.els.orgFaculty.innerHTML;
  assert.ok(html.indexOf('<option value="">All</option>') === 0);
  assert.ok(html.indexOf('value="__unmapped__">External / Unmapped<') !== -1);
  assert.ok(html.indexOf('value="ENAC">ENAC<') !== -1);
  assert.ok(page.els.orgInstitute.innerHTML.indexOf("No institute") !== -1);
  assert.ok(page.els.orgUnitStatus.innerHTML.indexOf(">Inactive<") !== -1);

  /* A selection survives re-rendering and an impossible one is reset. */
  page.state.org.faculty = "ENAC";
  page.renderOrgFilters();
  assert.strictEqual(page.els.orgFaculty.value, "ENAC");
  page.state.org.faculty = "GONE";
  page.renderOrgFilters();
  assert.strictEqual(page.state.org.faculty, "");
  assert.strictEqual(page.els.orgFaculty.value, "");

  assert.ok(
    page.orgHintText().indexOf("No OrgUnit registry snapshot") === 0,
    "the dashboard says honestly when there is no registry"
  );
  page.state.orgunits = { units: 1319, generated_at: "2026-12-22T11:03:42+00:00" };
  assert.ok(page.orgHintText().indexOf("1319 units") !== -1);
  assert.ok(page.orgHintText().indexOf("explicit metadata only") !== -1);
}

function cardSpeaksOfLabsNotEpflLabs() {
  const page = pageWithRecords();
  const html = page.renderCard(page.state.items[0]);
  assert.ok(html.indexOf('<span class="meta-label">Labs</span>') !== -1);
  assert.ok(html.indexOf("<span class=\"meta-label\">Parent units</span>") !== -1);
  assert.ok(html.indexOf("EPFL labs") === -1, "the card no longer says EPFL labs");
  const foreign = page.state.items.find(
    (item) => item.canonical_id === "10.5281/zenodo.5"
  );
  const foreignHtml = page.renderCard(foreign);
  assert.ok(foreignHtml.indexOf("ETH Zurich") !== -1);
  assert.ok(
    foreignHtml.indexOf("Not mapped") === -1,
    "the raw affiliation is shown verbatim, never replaced by a guessed lab"
  );
}

/* The registry annotation is searchable: a row whose published affiliation is
   only ``MACE`` is found by its faculty (``ENAC``) or institute (``IIE``), and
   the raw affiliations are never rewritten to make that happen. */
function searchFindsRowsThroughTheirUnitMatches() {
  const page = pageWithRecords();
  const merged = page.state.items.find(
    (item) => item.canonical_id === "10.5281/zenodo.3"
  );
  assert.ok(
    merged._search.indexOf("iinfcom") !== -1,
    "the derived institute acronym is part of the searchable text"
  );
  assert.ok(merged._search.indexOf("enac") !== -1);
  assert.ok(merged._search.indexOf("epfl enac iie mace") !== -1);

  page.state.search = "ENAC";
  assert.deepStrictEqual(ids(page), [
    "10.5281/zenodo.1",
    "10.5281/zenodo.3",
    "10.5281/zenodo.4"
  ]);
  page.state.search = "IIE";
  assert.deepStrictEqual(ids(page), ["10.5281/zenodo.1", "10.5281/zenodo.3"]);
  page.state.search = "IINFCOM";
  assert.deepStrictEqual(
    ids(page),
    ["10.5281/zenodo.3", "infoscience-20.500.14299/2"]
  );

  /* Searching a derived label touches nothing stored: the raw list still only
     holds what the repository published. */
  assert.deepStrictEqual(
    Array.from(page.state.items[0].affiliations), ["MACE"]);
  page.state.search = "";
  assert.strictEqual(ids(page).length, 5);
}

/* A card header carries one clean set of CRIS unit badges: the matched unit's
   acronym and the parents above it, deepest first, every acronym once. There
   is no "Unmapped" pill, no "|" divider and no raw Zenodo address in the
   header - the published strings stay in the Labs / Parent units rows and
   `External / Unmapped` is a sidebar option only. */
function cardShowsCrisUnitBadges() {
  const page = pageWithRecords();
  const merged = page.state.items.find(
    (item) => item.canonical_id === "10.5281/zenodo.3"
  );
  const html = page.renderCard(merged);

  /* MACE -> MACE, IIE, ENAC and DHLAB -> DHLAB, IINFCOM, IC. */
  assert.deepStrictEqual(
    Array.from(page.unitBadgeLabels(merged)),
    ["MACE", "IIE", "ENAC", "DHLAB", "IINFCOM", "IC"]
  );
  ["MACE", "IIE", "ENAC", "DHLAB", "IINFCOM", "IC"].forEach((label) => {
    assert.strictEqual(
      html.split('data-filter-tag="' + label + '"').length - 1,
      1,
      label + " appears exactly once, however many units name it"
    );
  });
  assert.strictEqual(
    html.split('data-filter-tag="EPFL"').length - 1,
    0,
    "the hierarchy root is never a unit badge"
  );
  assert.strictEqual(html.indexOf("unit-badges"), -1, "no wrapper and no divider");
  assert.strictEqual(html.indexOf("Unmapped"), -1, "no Unmapped pill on a card");
  assert.ok(html.indexOf('<span class="meta-label">Labs</span>') !== -1);
  /* The published affiliations stay in the Labs row, not in the badges. */
  assert.strictEqual(merged.affiliations.length, 2);
  assert.ok(html.indexOf('data-filter-tag="MACE"') !== -1);

  /* A foreign record: no badge, no pill, the raw affiliation in the Labs row. */
  const foreign = page.state.items.find(
    (item) => item.canonical_id === "10.5281/zenodo.5"
  );
  const foreignHtml = page.renderCard(foreign);
  assert.strictEqual(foreignHtml.indexOf("badge-unit"), -1, "an unmapped row claims no unit");
  assert.strictEqual(foreignHtml.indexOf("Unmapped"), -1, "and carries no Unmapped pill");
  assert.ok(foreignHtml.indexOf("ETH Zurich") !== -1);
  assert.strictEqual(
    foreignHtml.indexOf('data-filter-tag="ETH Zurich"'),
    -1,
    "a raw address never becomes a header badge"
  );

  /* Only the EPFL root matched: that is not a unit, so nothing is shown. */
  const epflOnly = page.renderCard({
    canonical_id: "10.5281/zenodo.93",
    affiliations: ["EPFL, Switzerland"],
    orgunit_matches: [
      {
        uuid: "epfl",
        acronym: "EPFL",
        name: "EPFL",
        unit_type: "ECOLE",
        active: true,
        faculty: "EPFL",
        institute: null,
        path: ["EPFL"],
        match_method: "segment"
      }
    ]
  });
  assert.strictEqual(
    epflOnly.indexOf("badge-unit"),
    -1,
    "the root alone names no unit"
  );

  /* A match entry with no path still names its unit. */
  assert.deepStrictEqual(
    Array.from(
      page.unitBadgeLabels({
        orgunit_matches: [
          { uuid: "g", acronym: "GRP1", faculty: null, institute: null, path: ["GRP1"] }
        ]
      })
    ),
    ["GRP1"]
  );
  assert.deepStrictEqual(
    Array.from(
      page.unitBadgeLabels({
        orgunit_matches: [{ uuid: "g", acronym: "GRP1", faculty: "ENAC" }]
      })
    ),
    ["GRP1", "ENAC"]
  );
  /* Repeated units never repeat their badge. */
  assert.deepStrictEqual(
    Array.from(page.unitBadgeLabels({ orgunit_matches: [MACE, MACE] })),
    ["MACE", "IIE", "ENAC"]
  );
  /* Six units with two ancestors each overflow the row behind one pill. */
  const many = [1, 2, 3, 4, 5, 6].map((index) => ({
    uuid: "u" + index,
    acronym: "L" + index,
    faculty: "F" + index,
    institute: "I" + index,
    path: ["EPFL", "F" + index, "I" + index, "L" + index]
  }));
  const busy = page.renderCard({ canonical_id: "x", orgunit_matches: many });
  assert.ok(busy.indexOf("data-collapsible-hidden") !== -1);
  assert.ok(
    busy.indexOf("+ 14 more") !== -1,
    "18 labels show 4 and hide 14 behind the pill"
  );
}

/* A record is matched to ONE unit, so the active filters must all hold on a
   single entry of `orgunit_matches` - never on two entries read apart. Reading
   them apart would let the root `EPFL` entry supply `faculty` while another
   entry supplies `unitType`. */
function orgFiltersMustMatchOneSingleEntry() {
  const page = createPage();
  const ROOT = {
    uuid: "epfl",
    acronym: "EPFL",
    name: "EPFL",
    unit_type: "ECOLE",
    active: true,
    faculty: "EPFL",
    institute: null,
    path: ["EPFL"],
    match_method: "exact"
  };
  const HERUS = {
    uuid: "herus",
    acronym: "HERUS",
    name: "Human-Environment Relations in Urban Systems",
    unit_type: "LABO",
    active: true,
    faculty: "ENAC",
    institute: "IIE",
    path: ["EPFL", "ENAC", "IIE", "HERUS"],
    match_method: "exact"
  };
  page.state.items = [
    { canonical_id: "root only", resource_class: "dataset", orgunit_matches: [ROOT] },
    { canonical_id: "root and lab", resource_class: "dataset", orgunit_matches: [ROOT, HERUS] },
    { canonical_id: "lab only", resource_class: "dataset", orgunit_matches: [HERUS] },
    { canonical_id: "unmapped", resource_class: "dataset", orgunit_matches: [] }
  ].map((row) => page.prepareItem(row));

  page.state.org.faculty = "EPFL";
  page.state.org.unitType = "LABO";
  page.state.org.unitStatus = "active";
  assert.deepStrictEqual(
    ids(page),
    [],
    "no single entry is an active EPFL-faculty laboratory"
  );

  page.state.org.unitStatus = "";
  assert.deepStrictEqual(ids(page), [], "faculty EPFL + LABO is still empty");

  /* ENAC + LABO keeps exactly the rows carrying one ENAC LABO entry. */
  page.state.org.faculty = "ENAC";
  assert.deepStrictEqual(ids(page), ["lab only", "root and lab"]);

  page.state.org.institute = "IIE";
  assert.deepStrictEqual(
    ids(page),
    ["lab only", "root and lab"],
    "the institute filter holds on the same entry"
  );

  page.state.org.institute = "IINFCOM";
  assert.deepStrictEqual(ids(page), [], "no entry is ENAC + LABO + IINFCOM");

  /* `External / Unmapped` means no match at all: it never combines with a
     unit dimension, and on its own it selects exactly the unmapped row. */
  page.state.org.faculty = page.ORG_UNMAPPED;
  page.state.org.institute = "";
  page.state.org.unitType = "";
  assert.deepStrictEqual(ids(page), ["unmapped"]);
  page.state.org.unitType = "LABO";
  assert.deepStrictEqual(ids(page), [], "a row cannot be unmapped and a LABO");
  page.state.org.faculty = "";
  assert.deepStrictEqual(ids(page), ["lab only", "root and lab"]);
}

/* Published affiliations are deduplicated on the normalized key: the same lab
   with and without a trailing period is one entry in the Labs row, while the
   stored list keeps both spellings and distinct spellings stay apart. */
function affiliationListsDedupeOnTheNormalizedKey() {
  const page = createPage();
  const periodic = [
    "Laboratory of Earthquake Engineering and Structural Dynamics (EESD), " +
      "École Polytechnique Fédérale de Lausanne (EPFL), 1015 Lausanne, Switzerland.",
    "Laboratory of Earthquake Engineering and Structural Dynamics (EESD), " +
      "École Polytechnique Fédérale de Lausanne (EPFL), 1015 Lausanne, Switzerland"
  ];
  assert.strictEqual(
    page.affiliationKey(periodic[0]),
    page.affiliationKey(periodic[1]),
    "a trailing period does not make a second lab"
  );
  assert.deepStrictEqual(Array.from(page.uniqueLabels(periodic)), [periodic[0]]);
  /* Case, accent and spacing do not make a second lab either. */
  assert.strictEqual(
    page.affiliationKey("  École Polytechnique Fédérale de Lausanne "),
    page.affiliationKey("ecole polytechnique federale de lausanne")
  );
  /* Distinct spellings are never collapsed into one another. */
  assert.deepStrictEqual(
    Array.from(
      page.uniqueLabels([
        "École Polytechnique Fédérale de Lausanne",
        "École Polytechnique Fédérale de Lausanne (EPFL)"
      ])
    ).length,
    2
  );

  const record = {
    canonical_id: "10.5281/zenodo.4307686",
    affiliations: [
      "ENAC, Switzerland.",
      "ENAC, Switzerland",
      "ETH Zurich"
    ],
    parent_orgs: ["ENAC, Switzerland", "ENAC, Switzerland."],
    orgunit_matches: []
  };
  const html = page.renderCard(record);
  assert.strictEqual(
    html.split("ENAC, Switzerland").length - 1,
    2,
    "once in the Labs row and once in the Parent units row"
  );
  /* Rendering only dedupes: the stored lists keep every spelling. */
  assert.deepStrictEqual(
    Array.from(record.affiliations),
    ["ENAC, Switzerland.", "ENAC, Switzerland", "ETH Zurich"]
  );
  /* The metrics count the same way: three rows of spellings are one lab. */
  page.state.items = record.affiliations.map((affiliation, index) =>
    page.prepareItem({
      canonical_id: "row" + index,
      resource_class: "dataset",
      affiliations: [affiliation]
    })
  );
  page.renderMetrics(page.state.items);
  assert.strictEqual(page.els.metricLabs.textContent, "2");
}

/* The Organisation block is collapsed, so the summary states how many unit
   filters are narrowing the list, and the count follows every change. */
function collapsedSummaryCountsActiveFilters() {
  const page = pageWithRecords();
  assert.strictEqual(page.els.orgActiveCount.textContent, "");
  assert.strictEqual(page.els.orgActiveCount.hidden, true);

  page.state.org.faculty = "ENAC";
  page.renderOrgFilters();
  assert.strictEqual(page.els.orgActiveCount.textContent, "(1 active)");
  assert.strictEqual(page.els.orgActiveCount.hidden, false);

  page.state.org.institute = "IIE";
  page.renderOrgFilters();
  assert.strictEqual(page.els.orgActiveCount.textContent, "(2 active)");

  page.state.org.unit = page.ORG_UNMAPPED;
  page.renderOrgFilters();
  assert.strictEqual(page.els.orgActiveCount.textContent, "(3 active)");

  /* Resetting to "All" clears the summary again. */
  page.state.org.faculty = "";
  page.state.org.institute = "";
  page.state.org.unit = "";
  page.renderOrgFilters();
  assert.strictEqual(page.els.orgActiveCount.textContent, "");
  assert.strictEqual(page.els.orgActiveCount.hidden, true);
}

/* A payload that carries items but no registry summary (an older backend, a
   partial fixture) must not blank the loaded registry mid-session. */
function payloadWithoutOrgUnitsKeepsTheRegistry() {
  const page = pageWithRecords();
  page.render = function () {};  // the payload path only, no DOM in this harness
  const summary = { units: 1319, generated_at: "2026-12-22T11:03:42+00:00" };
  page.state.orgunits = summary;

  page.applyPayload({ items: [] });
  assert.strictEqual(
    page.state.orgunits,
    summary,
    "a harvest payload without the key keeps the registry"
  );

  page.applyPayload({ items: [], orgunits: null });
  assert.strictEqual(page.state.orgunits, null, "an explicit null still clears it");

  page.applyPayload({ items: [], orgunits: summary });
  assert.strictEqual(page.state.orgunits, summary);

  page.applyPayload({ items: [], orgunits: { units: 1300 } });
  assert.strictEqual(page.state.orgunits.units, 1300);
}

countersCoverEveryRepository();
unitFiltersApplyToEveryRepository();
unmappedRowsStaySelectable();
enacToggleCountsZenodoRowsOfEnacUnits();
optionsExposeExternalAndReportedGaps();
cardSpeaksOfLabsNotEpflLabs();
searchFindsRowsThroughTheirUnitMatches();
cardShowsCrisUnitBadges();
orgFiltersMustMatchOneSingleEntry();
affiliationListsDedupeOnTheNormalizedKey();
collapsedSummaryCountsActiveFilters();
payloadWithoutOrgUnitsKeepsTheRegistry();
console.log("org filter guards: ok");

/* =========================================================================
   ENAC-IT4R Dataset & Repository Harvester - dashboard controller
   Vanilla ES2017, no build step, no external libraries.
   ========================================================================= */
"use strict";

var FALLBACK_FILTERS = [
  { key: "dataset", label: "Datasets Only", pill: "Datasets", classes: ["dataset"] },
  { key: "software", label: "Software Only", pill: "Software", classes: ["software"] },
  { key: "model_workflow", label: "Models & Workflows", pill: "Models & Workflows", classes: ["model", "workflow"] },
  { key: "other", label: "Other Research Products", pill: "Other Products", classes: ["other"] },
  { key: "all", label: "All Works", pill: "All Works", classes: ["dataset", "software", "model", "workflow", "other"] }
];

var SOURCE_LABELS = {
  merged: "Infoscience + Zenodo",
  infoscience: "Infoscience (DSpace 7)",
  zenodo: "Zenodo (EPFL Community)"
};

var state = {
  items: [],
  filters: FALLBACK_FILTERS.slice(),
  activeFilter: "dataset",
  search: "",
  dateFrom: "",
  dateTo: "",
  windowMode: "7d",
  toggles: { enac: false, code: false, funded: false, sync: false },
  lastRun: null,
  runs: [],
  logsCursor: 0,
  busy: false,
  generatedAt: null,
  /* Provenance partition of the whole database, published by /api/data. */
  partition: null,
  /* Organisational filters: one value per unit dimension. */
  org: { faculty: "", institute: "", unit: "", unitType: "", unitStatus: "" },
  /* Registry snapshot metadata (never the units themselves), from /api/data; a
     live harvest reports it too, and a payload that omits the key keeps it. */
  orgunits: null,
  /* Previewable extensions/basenames delivered by /api/data (backend registry). */
  previewExtensions: []
};

/* ------------------------------------------------- organisational filters */
/* A record is mapped to an EPFL unit by the backend from the strings it
   publishes (``orgunit_matches``, ``match_method``, ``match_status``:
   ``mapped`` to a unit, ``epfl_only`` when only the EPFL root answered,
   ``unresolved`` for an external or unidentified affiliation). An unmapped
   record is still listed: it is selected by the explicit ``External /
   Unmapped`` option rather than being dropped or guessed into a lab. Options
   are built from the units the stored records actually matched. */
var ORG_UNMAPPED = "__unmapped__";
var ORG_NONE = "__none__";
/* The registry root (EPFL itself). Every EPFL record matches it, so it names no
   unit: the card never shows it as a badge. */
var ORG_ROOT_ACRONYM = "EPFL";

var ORG_DIMENSIONS = [
  { key: "faculty", el: "orgFaculty", field: "faculty", noneLabel: "No faculty / root level" },
  { key: "institute", el: "orgInstitute", field: "institute", noneLabel: "No institute" },
  { key: "unit", el: "orgUnit", field: "acronym", noneLabel: "Unit not reported" },
  { key: "unitType", el: "orgUnitType", field: "unit_type", noneLabel: "Type not reported" },
  { key: "unitStatus", el: "orgUnitStatus", field: "active", noneLabel: "Status not reported" }
];

var orgOptionCache = {};

var els = {};

function $(id) {
  return document.getElementById(id);
}

/* ------------------------------------------------------------- utilities */
function escapeHtml(value) {
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function isMergedRecord(item) {
  var keys = asArray(item && item.source_keys);
  return keys.indexOf("infoscience") !== -1 && keys.indexOf("zenodo") !== -1;
}

/* Provenance partition. Every stored record falls into exactly one bucket, the
   same four the backend counts (models.source_bucket), so a total always equals
   the sum of its buckets. */
var SOURCE_BUCKETS = ["zenodo_only", "infoscience_only", "merged_both", "other_or_unknown"];

function sourceBucket(item) {
  var keys = asArray(item && item.source_keys);
  var hasZenodo = false;
  var hasInfoscience = false;
  for (var i = 0; i < keys.length; i += 1) {
    if (keys[i] === "zenodo") {
      hasZenodo = true;
    } else if (keys[i] === "infoscience") {
      hasInfoscience = true;
    } else {
      return "other_or_unknown";
    }
  }
  if (hasZenodo && hasInfoscience) {
    return "merged_both";
  }
  if (hasZenodo) {
    return "zenodo_only";
  }
  if (hasInfoscience) {
    return "infoscience_only";
  }
  return "other_or_unknown";
}

/** Partition a list of records: ``stored_total`` is its length, nothing else. */
function partitionOf(items) {
  var counts = { stored_total: items.length };
  for (var i = 0; i < SOURCE_BUCKETS.length; i += 1) {
    counts[SOURCE_BUCKETS[i]] = 0;
  }
  for (var j = 0; j < items.length; j += 1) {
    counts[sourceBucket(items[j])] += 1;
  }
  counts.zenodo_total = counts.zenodo_only + counts.merged_both;
  counts.infoscience_total = counts.infoscience_only + counts.merged_both;
  return counts;
}

/** UTC "YYYY-MM-DD HH:MM UTC" of an ISO timestamp; unparseable text is kept. */
function formatTimestamp(value) {
  var text = String(value === null || value === undefined ? "" : value);
  var parsed = new Date(text);
  if (!text || isNaN(parsed.getTime())) {
    return text;
  }
  return parsed.toISOString().slice(0, 16).replace("T", " ") + " UTC";
}

/** True for EPFL Infoscience handle DOIs, whose doi.org link lands on the record page. */
function isInfoscienceDoi(doi) {
  return /^10\.5075\/epfl\./i.test(String(doi || ""));
}

function isInfoscienceUrl(url) {
  return /^https?:\/\/([^/]+\.)?infoscience\.epfl\.ch(\/|$)/i.test(String(url || ""));
}

function looksLikeDoi(value) {
  return /^10\.\d{4,9}\//.test(String(value || ""));
}

function fallbackCopy(text, done) {
  try {
    var area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    var copied = document.execCommand("copy");
    document.body.removeChild(area);
    done(Boolean(copied));
  } catch (error) {
    done(false);
  }
}

function copyToClipboard(text, done) {
  if (typeof navigator !== "undefined" && navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(
      function () {
        done(true);
      },
      function () {
        fallbackCopy(text, done);
      }
    );
    return;
  }
  fallbackCopy(text, done);
}

function copyIdentifier(button) {
  var text = button.getAttribute("data-copy") || "";
  if (!text) {
    return;
  }
  copyToClipboard(text, function (copied) {
    button.textContent = copied ? (looksLikeDoi(text) ? "Copied DOI" : "Copied") : "Copy failed";
    button.classList.toggle("is-copied", copied);
    window.clearTimeout(button.copyTimer);
    button.copyTimer = window.setTimeout(function () {
      button.textContent = text;
      button.classList.remove("is-copied");
    }, 1400);
  });
}

/** Shared builder: every tag is a button whose tooltip and filter payload carry
    the full text, so a CSS-clamped header badge still reveals all of it. An
    explicit `tip` (a UI_GLOSSARY entry) replaces the bare text. The tooltip is
    a `data-tooltip` attribute, never a native `title`. */
function tagButton(value, className, tip) {
  var text = String(value === null || value === undefined ? "" : value);
  return '<button type="button" class="' + className + ' is-filterable" data-filter-tag="' +
    escapeHtml(text) + '"' + uiTooltipAttr(tip || text) + ">" + escapeHtml(text) + "</button>";
}

/** Every tag is rendered whole and stays clickable so it can drive the search. */
function filterableBadge(value, className, extraClass, tip) {
  return tagButton(value, "badge " + className + (extraClass ? " " + extraClass : ""), tip);
}

function applyTagFilter(text) {
  var value = String(text === null || text === undefined ? "" : text);
  state.search = value;
  els.search.value = value;
  render();
  els.search.classList.add("is-tag-flash");
  window.clearTimeout(applyTagFilter.timer);
  applyTagFilter.timer = window.setTimeout(function () {
    els.search.classList.remove("is-tag-flash");
  }, 900);
}

function safeUrl(value) {
  var text = String(value === null || value === undefined ? "" : value).trim();
  if (!text) {
    return "";
  }
  if (/^https?:\/\/[^\s]+$/i.test(text)) {
    return text;
  }
  return "";
}

function pad2(value) {
  return (value < 10 ? "0" : "") + value;
}

function toIsoDate(date) {
  return date.getFullYear() + "-" + pad2(date.getMonth() + 1) + "-" + pad2(date.getDate());
}

function addDays(date, days) {
  var copy = new Date(date.getTime());
  copy.setDate(copy.getDate() + days);
  return copy;
}

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function setStatus(text, kind) {
  els.statusText.textContent = text;
  els.statusDot.className = "status-dot" + (kind ? " is-" + kind : "");
}

function flashStatus(text, kind, timeout) {
  setStatus(text, kind || "ready");
  window.clearTimeout(flashStatus.timer);
  flashStatus.timer = window.setTimeout(function () {
    setStatus("Ready", "ready");
  }, timeout || 6000);
}

/* --------------------------------------------------------------- bootstrap */
function init() {
  els = {
    dateFrom: $("date-from"),
    dateTo: $("date-to"),
    search: $("search-input"),
    toggleEnac: $("toggle-enac"),
    toggleCode: $("toggle-code"),
    toggleFunded: $("toggle-funded"),
    toggleSync: $("toggle-sync"),
    runButton: $("run-harvest"),
    exportCsv: $("export-csv"),
    exportJson: $("export-json"),
    clearConsole: $("clear-console"),
    consoleLog: $("console-log"),
    presetGrid: $("preset-grid"),
    filterPills: $("filter-pills"),
    datasetList: $("dataset-list"),
    emptyState: $("empty-state"),
    emptyTitle: $("empty-title"),
    emptyCopy: $("empty-copy"),
    resultCount: $("result-count"),
    windowLabel: $("window-label"),
    viewMeta: $("view-meta"),
    dbMeta: $("db-meta"),
    orgFaculty: $("filter-faculty"),
    orgInstitute: $("filter-institute"),
    orgUnit: $("filter-unit"),
    orgUnitType: $("filter-unit-type"),
    orgUnitStatus: $("filter-unit-status"),
    orgHint: $("org-hint"),
    orgActiveCount: $("org-active-count"),
    metricRecords: $("metric-records"),
    metricLabs: $("metric-labs"),
    metricNew: $("metric-new"),
    metricUpdated: $("metric-updated"),
    metricsHint: $("metrics-hint"),
    statusDot: $("status-dot"),
    statusText: $("status-text"),
    glossaryToggle: $("glossary-toggle"),
    glossaryPanel: $("glossary-panel"),
    glossaryClose: $("glossary-close"),
    glossarySearch: $("glossary-search"),
    glossaryCount: $("glossary-count"),
    glossaryBody: $("glossary-body")
  };

  initPreview();
  applyUiGlossary(document); /* data-tip keys to data-tooltip text */
  uiTooltipInit(); /* one floating tooltip for every data-tooltip element */
  initGlossaryPanel();
  applyPreset("7d");
  renderFilterPills();
  bindEvents();
  bindGlossaryPanel();
  appendConsoleEmpty();

  loadData();
  pollLogsNow();
}

function bindEvents() {
  els.presetGrid.addEventListener("click", function (event) {
    var button = event.target.closest("[data-preset]");
    if (!button) {
      return;
    }
    applyPreset(button.getAttribute("data-preset"));
    render();
  });

  els.dateFrom.addEventListener("change", function () {
    state.dateFrom = els.dateFrom.value;
    state.windowMode = "custom";
    clearPresetHighlight();
    render();
  });

  els.dateTo.addEventListener("change", function () {
    state.dateTo = els.dateTo.value;
    state.windowMode = "custom";
    clearPresetHighlight();
    render();
  });

  els.search.addEventListener("input", function () {
    state.search = els.search.value.trim();
    render();
  });

  els.toggleEnac.addEventListener("change", function () {
    state.toggles.enac = els.toggleEnac.checked;
    render();
  });

  els.toggleCode.addEventListener("change", function () {
    state.toggles.code = els.toggleCode.checked;
    render();
  });

  els.toggleFunded.addEventListener("change", function () {
    state.toggles.funded = els.toggleFunded.checked;
    render();
  });

  els.toggleSync.addEventListener("change", function () {
    state.toggles.sync = els.toggleSync.checked;
    render();
  });

  for (var i = 0; i < ORG_DIMENSIONS.length; i += 1) {
    (function (dimension) {
      var select = els[dimension.el];
      if (!select) {
        return;
      }
      select.addEventListener("change", function () {
        state.org[dimension.key] = select.value;
        render();
      });
    })(ORG_DIMENSIONS[i]);
  }

  els.runButton.addEventListener("click", runHarvest);
  els.exportCsv.addEventListener("click", exportCsv);
  els.exportJson.addEventListener("click", exportJsonFile);
  els.datasetList.addEventListener("click", function (event) {
    var previewTrigger = event.target.closest("[data-preview-id]");
    if (previewTrigger) {
      openPreviewByKey(previewTrigger.getAttribute("data-preview-id"));
      return;
    }
    var copyTarget = event.target.closest("[data-copy]");
    if (copyTarget) {
      copyIdentifier(copyTarget);
      return;
    }
    var toggle = event.target.closest("[data-collapsible-toggle]");
    if (toggle) {
      toggleCollapsible(toggle);
      return;
    }
    var tag = event.target.closest("[data-filter-tag]");
    if (tag) {
      applyTagFilter(tag.getAttribute("data-filter-tag"));
    }
  });
  els.filterPills.addEventListener("click", function (event) {
    var pill = event.target.closest("[data-filter]");
    if (!pill) {
      return;
    }
    state.activeFilter = pill.getAttribute("data-filter");
    render();
  });
  els.clearConsole.addEventListener("click", function () {
    els.consoleLog.innerHTML = "";
    appendConsoleEmpty();
  });
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) {
      pollLogsNow();
    } else {
      scheduleLogPoll();
    }
  });
}

/* ---------------------------------------------------------- glossary panel */
/* One compact `?` button in the header opens a read-only, searchable list
   built from the very same UI_GLOSSARY entries every tooltip reads, so there
   is no second copy of the prose to maintain. No routing, no extra page. */
function initGlossaryPanel() {
  renderGlossaryPanel("");
}

/** Re-render the panel body for `query` and refresh its live count. */
function renderGlossaryPanel(query) {
  if (!els.glossaryBody || typeof uiGlossaryPanelView !== "function") {
    return;
  }
  var view = uiGlossaryPanelView(query);
  els.glossaryBody.innerHTML = view.html;
  if (els.glossaryCount) {
    els.glossaryCount.textContent = view.count
      ? view.count + (view.count === 1 ? " term" : " terms")
      : "No matching terms";
  }
}

function glossaryPanelOpen() {
  return Boolean(els.glossaryPanel && !els.glossaryPanel.hidden);
}

function setGlossaryPanel(open) {
  if (!els.glossaryPanel || !els.glossaryToggle) {
    return;
  }
  els.glossaryPanel.hidden = !open;
  els.glossaryToggle.setAttribute("aria-expanded", open ? "true" : "false");
  if (open) {
    /* The search box is the reason the panel opens: land the caret in it. */
    if (els.glossarySearch && typeof els.glossarySearch.focus === "function") {
      els.glossarySearch.focus();
    }
    return;
  }
  /* Reopening always starts from the full list, not the last search. */
  if (els.glossarySearch) {
    els.glossarySearch.value = "";
  }
  renderGlossaryPanel("");
}

function bindGlossaryPanel() {
  if (els.glossaryToggle) {
    els.glossaryToggle.addEventListener("click", function () {
      setGlossaryPanel(!glossaryPanelOpen());
    });
  }
  if (els.glossaryClose) {
    els.glossaryClose.addEventListener("click", function () {
      setGlossaryPanel(false);
      focusGlossaryToggle();
    });
  }
  if (els.glossarySearch) {
    els.glossarySearch.addEventListener("input", function () {
      renderGlossaryPanel(els.glossarySearch.value);
    });
  }
  document.addEventListener("keydown", function (event) {
    if (!event || event.key !== "Escape" || !glossaryPanelOpen()) {
      return;
    }
    /* Escape clears a search first; a second Escape closes the panel. */
    if (els.glossarySearch && els.glossarySearch.value) {
      els.glossarySearch.value = "";
      renderGlossaryPanel("");
      return;
    }
    setGlossaryPanel(false);
    focusGlossaryToggle();
  });
  document.addEventListener("click", function (event) {
    if (!glossaryPanelOpen() || !event || !event.target) {
      return;
    }
    var target = event.target;
    if (typeof target.closest !== "function") {
      return;
    }
    /* A click inside the panel or on its toggle keeps the panel open. */
    if (target.closest("#glossary-panel") || target.closest("#glossary-toggle")) {
      return;
    }
    setGlossaryPanel(false);
  });
}

function focusGlossaryToggle() {
  if (els.glossaryToggle && typeof els.glossaryToggle.focus === "function") {
    els.glossaryToggle.focus();
  }
}

function applyPreset(key) {
  var button = document.querySelector('[data-preset="' + key + '"]');
  var days = button ? Number(button.getAttribute("data-days")) : 7;
  var today = new Date();

  if (days > 0) {
    state.dateFrom = toIsoDate(addDays(today, -(days - 1)));
    state.dateTo = toIsoDate(today);
  } else {
    state.dateFrom = "";
    state.dateTo = toIsoDate(today);
  }
  state.windowMode = key;

  els.dateFrom.value = state.dateFrom;
  els.dateTo.value = state.dateTo;

  var presets = els.presetGrid.querySelectorAll("[data-preset]");
  for (var i = 0; i < presets.length; i += 1) {
    presets[i].classList.toggle(
      "is-active",
      presets[i].getAttribute("data-preset") === key
    );
  }
}

function clearPresetHighlight() {
  var presets = els.presetGrid.querySelectorAll("[data-preset]");
  for (var i = 0; i < presets.length; i += 1) {
    presets[i].classList.remove("is-active");
  }
}

function windowLabel() {
  var presetLabels = {
    "7d": "Last 7 days",
    "14d": "Last 14 days",
    "30d": "Last 30 days",
    "90d": "Last 90 days",
    "365d": "Last 12 months"
  };
  if (state.windowMode === "all") {
    return "All stored time";
  }
  var range = "";
  if (state.dateFrom && state.dateTo) {
    range = state.dateFrom + " \u2192 " + state.dateTo;
  } else if (state.dateTo) {
    range = "up to " + state.dateTo;
  } else if (state.dateFrom) {
    range = "from " + state.dateFrom;
  }
  var preset = presetLabels[state.windowMode];
  if (preset && range) {
    return preset + " \u00b7 " + range;
  }
  return range || "All stored time";
}

/* ------------------------------------------------------------ data loading */
function findFilter(key) {
  for (var i = 0; i < state.filters.length; i += 1) {
    if (state.filters[i].key === key) {
      return state.filters[i];
    }
  }
  return null;
}

function buildHaystack(item) {
  var parts = [
    item.title,
    item.abstract,
    item.resource_type,
    item.resource_class,
    item.source,
    item.code_repo,
    item.doi,
    item.license,
    item.access_rights,
    item.publication_date,
    item.created_date
  ];
  parts = parts.concat(
    asArray(item.authors),
    asArray(item.affiliations),
    asArray(item.parent_orgs),
    asArray(item.unit_managers),
    asArray(item.author_orcids),
    asArray(item.funding),
    asArray(item.keywords)
  );
  /* The registry annotation is searchable too: a Zenodo row whose raw
     affiliation is only ``MACE`` is found by ``ENAC`` or ``IIE`` because the
     derived match names its faculty, institute and path. */
  parts = parts.concat(orgunitMatchParts(item));
  var files = item.file_summary || {};
  if (files.total_human) {
    parts.push(files.total_human);
  }
  parts = parts.concat(asArray(files.extensions));
  return parts.join(" ").toLowerCase();
}

/** Derived unit fields of one record, for search only (never stored or shown
    in place of the raw affiliations and parent units). */
function orgunitMatchParts(item) {
  var matches = asArray(item && item.orgunit_matches);
  var parts = [];
  for (var i = 0; i < matches.length; i += 1) {
    var match = matches[i] || {};
    parts.push(match.faculty, match.institute, match.acronym, match.name, match.unit_type);
    parts = parts.concat(asArray(match.path));
  }
  return parts;
}

function prepareItem(item) {
  var copy = Object.assign({}, item);
  copy._search = buildHaystack(copy);
  return copy;
}

function applyPayload(payload) {
  if (Array.isArray(payload.items)) {
    state.items = payload.items.map(prepareItem);
  }
  if (Array.isArray(payload.filters) && payload.filters.length) {
    state.filters = payload.filters;
  }
  if (payload.last_run) {
    state.lastRun = payload.last_run;
  } else if (payload.run) {
    state.lastRun = payload.run;
  }
  if (Array.isArray(payload.runs) && payload.runs.length) {
    state.runs = payload.runs;
  }
  if (Array.isArray(payload.preview_extensions)) {
    state.previewExtensions = payload.preview_extensions;
  }
  state.partition = payload.partition || null;
  /* A payload without the key (an older backend, a partial fixture) must never
     blank a loaded registry: only an explicit value - a summary or ``null`` -
     replaces it, so the Organisation filters survive a live harvest. */
  if (payload.orgunits !== undefined) {
    state.orgunits = payload.orgunits || null;
  }
  state.generatedAt = payload.generated_at || new Date().toISOString();

  if (!findFilter(state.activeFilter)) {
    state.activeFilter = payload.default_filter && findFilter(payload.default_filter)
      ? payload.default_filter
      : "dataset";
  }

  render();
}

async function loadData() {
  try {
    var response = await fetch("/api/data", { cache: "no-store" });
    if (!response.ok) {
      throw new Error("HTTP " + response.status);
    }
    var payload = await response.json();
    applyPayload(payload);
    setStatus("Ready", "ready");
  } catch (error) {
    setStatus("Storage unavailable", "error");
    appendLogLine("ERROR", "Cannot read /api/data: " + error.message);
  }
}

/* ---------------------------------------------------------------- harvest */
function setBusy(busy) {
  state.busy = busy;
  els.runButton.disabled = busy;
  els.runButton.textContent = busy ? "Harvesting..." : "Run Scraper (Live API)";
}

async function runHarvest() {
  if (state.busy) {
    return;
  }
  setBusy(true);
  setStatus("Harvesting live APIs...", "busy");
  pollLogsNow();

  var params = new URLSearchParams();
  params.set("type", state.activeFilter);
  /* "All Time" means: as much history as the per-run page caps allow. */
  if (state.windowMode === "all" && !state.dateFrom) {
    params.set("from", "1900-01-01");
  } else if (state.dateFrom) {
    params.set("from", state.dateFrom);
  }
  params.set("to", state.dateTo || toIsoDate(new Date()));

  try {
    var response = await fetch("/api/harvest?" + params.toString(), { cache: "no-store" });
    var payload = await response.json();
    if (!response.ok) {
      throw new Error(payload.detail || payload.error || "HTTP " + response.status);
    }

    applyPayload(payload);

    var counts = payload.counts || {};
    var message = "Harvest complete: " + (counts.new || 0) + " new, " +
      (counts.updated || 0) + " updated, " + (counts.stored || 0) + " stored";
    flashStatus(message, "ready", 9000);
    appendLogLine("INFO", message);
  } catch (error) {
    setStatus("Harvest failed", "error");
    appendLogLine("ERROR", "Harvest failed: " + error.message);
  } finally {
    setBusy(false);
    pollLogsNow();
  }
}

/* ------------------------------------------------------------ live console */
function appendConsoleEmpty() {
  var empty = document.createElement("div");
  empty.className = "console-empty";
  empty.textContent = "Waiting for the first harvest...";
  els.consoleLog.appendChild(empty);
}

function removeConsoleEmpty() {
  var empty = els.consoleLog.querySelector(".console-empty");
  if (empty) {
    empty.parentNode.removeChild(empty);
  }
}

function appendLogLine(level, message) {
  appendLogLines([{ level: level, message: message, timestamp: "" }]);
}

function appendLogLines(entries) {
  var log = els.consoleLog;
  var nearBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 80;
  removeConsoleEmpty();

  var fragment = document.createDocumentFragment();
  for (var i = 0; i < entries.length; i += 1) {
    var entry = entries[i] || {};
    var line = document.createElement("div");
    line.className = "console-line level-" + String(entry.level || "INFO").toUpperCase();

    var time = document.createElement("span");
    time.className = "console-time";
    time.textContent = entry.timestamp || "";

    var message = document.createElement("span");
    message.className = "console-msg";
    message.textContent = entry.message || "";

    line.appendChild(time);
    line.appendChild(message);
    fragment.appendChild(line);
  }
  log.appendChild(fragment);

  while (log.children.length > 400) {
    log.removeChild(log.firstChild);
  }
  if (nearBottom) {
    log.scrollTop = log.scrollHeight;
  }
}

/* -------------------------------------------------- adaptive log polling */
/* Fast polling only matters while a harvest runs; an idle dashboard refreshes
   slowly, and a background tab does not poll at all until it is visible again. */
var LOG_POLL_BUSY_MS = 1500;
var LOG_POLL_IDLE_MS = 10000;
var logPollTimer = null;

function scheduleLogPoll() {
  if (logPollTimer) {
    window.clearTimeout(logPollTimer);
    logPollTimer = null;
  }
  if (document.hidden) {
    return;
  }
  logPollTimer = window.setTimeout(async function () {
    logPollTimer = null;
    await pollLogs();
    scheduleLogPoll();
  }, state.busy ? LOG_POLL_BUSY_MS : LOG_POLL_IDLE_MS);
}

/** Immediate refresh (harvest start/finish, tab focus) plus a fresh timer. */
function pollLogsNow() {
  pollLogs();
  scheduleLogPoll();
}

async function pollLogs() {
  try {
    var response = await fetch("/api/logs?since=" + state.logsCursor, { cache: "no-store" });
    if (!response.ok) {
      return;
    }
    var payload = await response.json();
    if (typeof payload.cursor === "number") {
      state.logsCursor = payload.cursor;
    }
    var entries = asArray(payload.entries);
    if (entries.length) {
      appendLogLines(entries);
    }
  } catch (error) {
    /* the console simply keeps polling */
  }
}

/* -------------------------------------------------------------- filtering */
function inWindow(dateIso) {
  if (state.windowMode === "all" && !state.dateFrom) {
    return true;
  }
  if (!state.dateFrom && !state.dateTo) {
    return true;
  }
  if (!dateIso) {
    return true;
  }
  if (state.dateFrom && dateIso < state.dateFrom) {
    return false;
  }
  if (state.dateTo && dateIso > state.dateTo) {
    return false;
  }
  return true;
}

/** True when the record belongs to an ENAC unit, from the registry match first
    (a Zenodo record whose affiliation names an ENAC lab counts too), then from
    the Infoscience parent-org list the scraper stored. */
function hasEnacUnit(item) {
  var matches = asArray(item.orgunit_matches);
  for (var i = 0; i < matches.length; i += 1) {
    var match = matches[i];
    if (String(match.faculty || "").toUpperCase() === "ENAC") {
      return true;
    }
    var path = asArray(match.path);
    for (var j = 0; j < path.length; j += 1) {
      if (String(path[j]).toUpperCase() === "ENAC") {
        return true;
      }
    }
  }
  var orgs = asArray(item.parent_orgs);
  for (var k = 0; k < orgs.length; k += 1) {
    if (String(orgs[k]).toUpperCase().indexOf("ENAC") !== -1) {
      return true;
    }
  }
  return false;
}

/** Value of one match along one organisational dimension. */
function orgValueOf(match, dimension) {
  if (dimension.key === "unitStatus") {
    if (match.active === true) {
      return "active";
    }
    if (match.active === false) {
      return "inactive";
    }
    return ORG_NONE;
  }
  var value = match[dimension.field];
  return value === null || value === undefined || value === "" ? ORG_NONE : String(value);
}

/** Every organisational filter must pass, and they must pass on ONE matched
    unit: a record is matched to a concrete unit, never assembled out of two
    entries. `faculty = EPFL` + `unitType = LABO` must stay empty instead of
    pulling in a lab whose faculty is ENAC because the root `EPFL` entry
    supplied the faculty. `External / Unmapped` means the record has no match
    at all, so it cannot be combined with a unit dimension. */
function passesOrgFilters(item) {
  var matches = asArray(item.orgunit_matches);
  var unitDims = [];
  var i;
  for (i = 0; i < ORG_DIMENSIONS.length; i += 1) {
    var wanted = state.org[ORG_DIMENSIONS[i].key];
    if (!wanted) {
      continue;
    }
    if (wanted === ORG_UNMAPPED) {
      if (matches.length) {
        return false;
      }
      continue;
    }
    unitDims.push(ORG_DIMENSIONS[i]);
  }
  if (!unitDims.length) {
    return true;
  }
  for (i = 0; i < matches.length; i += 1) {
    var sameEntry = true;
    for (var j = 0; j < unitDims.length; j += 1) {
      if (orgValueOf(matches[i], unitDims[j]) !== state.org[unitDims[j].key]) {
        sameEntry = false;
        break;
      }
    }
    if (sameEntry) {
      return true;
    }
  }
  return false;
}

function filterItems(options) {
  var ignoreClass = Boolean(options && options.ignoreClass);
  var spec = findFilter(state.activeFilter);
  var classes = spec ? asArray(spec.classes) : [];
  var query = state.search.toLowerCase();

  return state.items.filter(function (item) {
    if (!ignoreClass && classes.length && classes.indexOf(item.resource_class) === -1) {
      return false;
    }
    if (!inWindow(item.window_date)) {
      return false;
    }
    if (!passesOrgFilters(item)) {
      return false;
    }
    if (state.toggles.enac && !hasEnacUnit(item)) {
      return false;
    }
    if (state.toggles.code && !item.code_repo) {
      return false;
    }
    if (state.toggles.funded && asArray(item.funding).length === 0) {
      return false;
    }
    if (
      state.toggles.sync &&
      item.sync_status !== "new" &&
      item.sync_status !== "updated"
    ) {
      return false;
    }
    if (query && String(item._search || "").indexOf(query) === -1) {
      return false;
    }
    return true;
  });
}

function sourceLabel(item) {
  var keys = asArray(item.source_keys);
  var hasInfoscience = keys.indexOf("infoscience") !== -1;
  var hasZenodo = keys.indexOf("zenodo") !== -1;
  if (hasInfoscience && hasZenodo) {
    return SOURCE_LABELS.merged;
  }
  if (hasInfoscience) {
    return SOURCE_LABELS.infoscience;
  }
  if (hasZenodo) {
    return SOURCE_LABELS.zenodo;
  }
  return item.source || "Unknown repository";
}

/* --------------------------------------------------------------- rendering */
/** Distinct option values per dimension, from the units the records matched. */
function orgOptions() {
  var options = {};
  for (var i = 0; i < ORG_DIMENSIONS.length; i += 1) {
    var dimension = ORG_DIMENSIONS[i];
    var seen = {};
    var values = [];
    var hasNone = false;
    var hasUnmapped = false;
    for (var j = 0; j < state.items.length; j += 1) {
      var matches = asArray(state.items[j].orgunit_matches);
      if (!matches.length) {
        hasUnmapped = true;
        continue;
      }
      for (var k = 0; k < matches.length; k += 1) {
        var value = orgValueOf(matches[k], dimension);
        if (value === ORG_NONE) {
          hasNone = true;
        } else if (!seen[value]) {
          seen[value] = true;
          values.push(value);
        }
      }
    }
    values.sort();
    options[dimension.key] = {
      values: values,
      hasNone: hasNone,
      hasUnmapped: hasUnmapped
    };
  }
  return options;
}

function optionLabel(dimension, value) {
  if (dimension.key === "unitStatus") {
    return value === "active" ? "Active" : "Inactive";
  }
  return value;
}

function orgOptionsHtml(dimension, info) {
  var html = '<option value="">All</option>';
  if (info.hasUnmapped) {
    html += '<option value="' + ORG_UNMAPPED + '">External / Unmapped</option>';
  }
  for (var i = 0; i < info.values.length; i += 1) {
    html += '<option value="' + escapeHtml(info.values[i]) + '">' +
      escapeHtml(optionLabel(dimension, info.values[i])) + "</option>";
  }
  if (info.hasNone) {
    html += '<option value="' + ORG_NONE + '">' + escapeHtml(dimension.noneLabel) + "</option>";
  }
  return html;
}

/** Rebuild a select only when its option set changed, and never lose the value. */
function renderOrgFilters() {
  var options = orgOptions();
  for (var i = 0; i < ORG_DIMENSIONS.length; i += 1) {
    var dimension = ORG_DIMENSIONS[i];
    var select = els[dimension.el];
    if (!select) {
      continue;
    }
    var info = options[dimension.key];
    var signature = info.values.join("|") +
      (info.hasNone ? "~" : "") + (info.hasUnmapped ? "#" : "");
    if (orgOptionCache[dimension.key] !== signature) {
      select.innerHTML = orgOptionsHtml(dimension, info);
      orgOptionCache[dimension.key] = signature;
    }
    var available = state.org[dimension.key] || "";
    if (available === ORG_UNMAPPED && !info.hasUnmapped) {
      available = "";
    } else if (available === ORG_NONE && !info.hasNone) {
      available = "";
    } else if (
      available &&
      available !== ORG_UNMAPPED &&
      available !== ORG_NONE &&
      info.values.indexOf(available) === -1
    ) {
      available = "";
    }
    state.org[dimension.key] = available;
    if (select.value !== available) {
      select.value = available;
    }
  }
  if (els.orgHint) {
    els.orgHint.textContent = orgHintText();
  }
  renderOrgActiveCount();
}

/** Active unit filters shown in the collapsed `<summary>` ("(2 active)"). */
function renderOrgActiveCount() {
  if (!els.orgActiveCount) {
    return;
  }
  var active = 0;
  for (var i = 0; i < ORG_DIMENSIONS.length; i += 1) {
    if (state.org[ORG_DIMENSIONS[i].key]) {
      active += 1;
    }
  }
  els.orgActiveCount.textContent = active ? "(" + active + " active)" : "";
  els.orgActiveCount.hidden = active === 0;
}

function orgHintText() {
  var info = state.orgunits;
  var head = info && info.units
    ? "EPFL OrgUnit registry: " + info.units + " units, snapshot " +
      formatTimestamp(info.generated_at) + "."
    : "No OrgUnit registry snapshot loaded - run python run.py --orgunits to map records.";
  return head + " Mapping uses explicit metadata only; unmapped records stay listed and selectable.";
}

function render() {
  renderOrgFilters();
  var items = filterItems();
  renderMetrics(items);
  renderResultsBar(items);
  renderFilterPills();
  renderCards(items);
}

function renderMetrics(items) {
  var labs = {};
  var labCount = 0;
  for (var i = 0; i < items.length; i += 1) {
    var affiliations = asArray(items[i].affiliations);
    for (var j = 0; j < affiliations.length; j += 1) {
      var key = affiliationKey(affiliations[j]);
      if (key && !labs[key]) {
        labs[key] = true;
        labCount += 1;
      }
    }
  }

  var run = state.lastRun || {};
  els.metricRecords.textContent = String(items.length);
  els.metricLabs.textContent = String(labCount);
  els.metricNew.textContent = String(run.new_count || 0);
  els.metricUpdated.textContent = String(run.updated_count || 0);

  if (run.run_at) {
    els.metricsHint.textContent =
      "Last run " + formatTimestamp(run.run_at) +
      " \u00b7 " + (run.date_from || "?") + " \u2192 " + (run.date_to || "?") +
      " \u00b7 " + (run.total_records || 0) + " records in the DB at that run";
  } else {
    els.metricsHint.textContent = "No harvest yet in this session.";
  }
}

/** One source chip: its colored dot, its name, its count and its tooltip. */
function metaChip(tone, label, count, tipKey) {
  return '<span class="meta-chip"' + uiTooltipAttr(uiTip(tipKey)) +
    '><span class="meta-dot is-' + tone +
    '" aria-hidden="true"></span>' + escapeHtml(label) +
    " <b>" + count + "</b></span>";
}

/** The sources of one scope; `Unknown` only appears when it is not zero. */
function partitionChips(counts, scope) {
  var prefix = scope === "view" ? "view" : "db";
  var html = metaChip("zenodo", "Zenodo", counts.zenodo_only,
      "metrics." + prefix + "Zenodo") +
    metaChip("infoscience", "Infoscience", counts.infoscience_only,
      "metrics." + prefix + "Infoscience") +
    metaChip("merged", "Merged", counts.merged_both,
      "metrics." + prefix + "Merged");
  if (counts.other_or_unknown) {
    html += metaChip("unknown", "Unknown", counts.other_or_unknown,
      "metrics." + prefix + "Unknown");
  }
  return html;
}

/** "452 Zenodo, 516 Infoscience incl. merged"; the tooltip spells the math out. */
function totalsNote(counts) {
  var stored = counts.zenodo_only + counts.infoscience_only + counts.merged_both +
    (counts.other_or_unknown || 0);
  var arithmetic = counts.zenodo_only + " Zenodo-only + " +
    counts.infoscience_only + " Infoscience-only + " + counts.merged_both +
    " merged = " + stored + " stored";
  if (counts.other_or_unknown) {
    arithmetic += " (+ " + counts.other_or_unknown + " unknown)";
  }
  var tip = uiTip("metrics.totalsNote", arithmetic);
  return '<span class="meta-note tip-mark"' + uiTooltipAttr(tip) + ">" +
    counts.zenodo_total + " Zenodo, " + counts.infoscience_total +
    " Infoscience incl. merged</span>";
}

function renderResultsBar(items) {
  els.resultCount.textContent = String(items.length);
  els.windowLabel.textContent = windowLabel();

  /* View scope: what the active filters keep (`#result-count` holds the total). */
  var view = partitionOf(items);
  els.viewMeta.innerHTML =
    '<span class="meta-scope tip-mark"' +
    uiTooltipAttr(uiTip("metrics.viewScope")) +
    ">View</span>" + partitionChips(view, "view");

  /* Database scope: every row SQLite holds, whatever the filters, plus the
     payload time as a muted pill. */
  var db = state.partition || partitionOf(state.items);
  var html = '<span class="meta-scope tip-mark"' +
    uiTooltipAttr(uiTip("metrics.dbScope")) + ">Database</span>" +
    '<span class="meta-total tip-mark"' +
    uiTooltipAttr(uiTip("metrics.dbStored")) +
    ">" + db.stored_total + " stored</span>" +
    partitionChips(db, "db") + totalsNote(db);
  if (state.generatedAt) {
    html += '<span class="meta-divider" aria-hidden="true"></span>' +
      '<span class="meta-pill"' + uiTooltipAttr(uiTip("metrics.snapshot")) +
      ">" + escapeHtml(formatTimestamp(state.generatedAt)) + "</span>";
  }
  els.dbMeta.innerHTML = html;
}

function renderFilterPills() {
  var base = filterItems({ ignoreClass: true });
  var html = "";

  for (var i = 0; i < state.filters.length; i += 1) {
    var spec = state.filters[i];
    var classes = asArray(spec.classes);
    var count = 0;
    for (var j = 0; j < base.length; j += 1) {
      if (classes.indexOf(base[j].resource_class) !== -1) {
        count += 1;
      }
    }
    var active = spec.key === state.activeFilter;
    var tip = spec.description || spec.label;
    html += '<button type="button" class="filter-pill' + (active ? " is-active" : "") +
      '" data-filter="' + escapeHtml(spec.key) + '" role="tab" aria-selected="' +
      (active ? "true" : "false") + '"' + uiTooltipAttr(tip) +
      ">" + escapeHtml(spec.pill || spec.label) +
      ' <span class="pill-count">' + count + "</span></button>";
  }
  els.filterPills.innerHTML = html;
}

function metaRow(label, valueHtml, tipKey) {
  return '<div class="meta-row"' + uiTooltipAttr(uiTip(tipKey)) + ">" +
    '<span class="meta-label">' + escapeHtml(label) + "</span>" +
    valueHtml +
    "</div>";
}

function mutedValue(text) {
  return '<span class="meta-value is-muted">' + escapeHtml(text) + "</span>";
}

/* ------------------------------------------------------ collapsible content */
/* One contract for every overflow: a `.collapsible` wrapper whose body is
   swapped in place (prose) or whose hidden tail is revealed (lists), driven by
   the single `[data-collapsible-toggle]` pill. A field never mixes controls:
   prose gets "Show more", lists get "+ N more". */
var ABSTRACT_CHAR_LIMIT = 280;     /* prose preview on the card */
var SINGLE_VALUE_CHAR_LIMIT = 160; /* one huge affiliation becomes prose */

function collapsiblePill(moreLabel, lessLabel, extraAttributes) {
  return '<button type="button" class="inline-expand-btn" data-collapsible-toggle' +
    ' aria-expanded="false"' +
    ' data-more-label="' + escapeHtml(moreLabel) + '"' +
    ' data-less-label="' + escapeHtml(lessLabel) + '"' +
    (extraAttributes || "") + ">" + escapeHtml(moreLabel) + "</button>";
}

/** Clip prose at `charLimit` behind a Show more / Show less pill. */
function renderCollapsibleText(text, charLimit) {
  var value = String(text === null || text === undefined ? "" : text);
  if (value.length <= charLimit) {
    return escapeHtml(value);
  }
  var shortText = value.slice(0, charLimit).replace(/\s+$/, "") + "\u2026";
  return '<span class="collapsible" data-collapsible>' +
    '<span data-collapsible-body>' + escapeHtml(shortText) + "</span> " +
    collapsiblePill(
      "Show more",
      "Show less",
      ' data-short="' + escapeHtml(shortText) + '"' +
        ' data-full="' + escapeHtml(value) + '"'
    ) +
  "</span>";
}

/** Join items, hiding the tail once `maxItems` or the row budget is exceeded. */
function renderCollapsibleItems(items, options) {
  var settings = options || {};
  var textOf =
    settings.textOf ||
    function (value) {
      return String(value === null || value === undefined ? "" : value);
    };
  var list = asArray(items).filter(function (value) {
    return textOf(value).trim() !== "";
  });
  if (!list.length) {
    return "";
  }
  var maxItems = settings.maxItems || list.length;
  var charLimit = settings.charLimit || Infinity;
  var separator = settings.separator === undefined ? " \u00b7 " : settings.separator;
  /* Every rendered tag also spends its own padding and the flex gap, so a badge
     or chip row is budgeted in row characters instead of item count alone. */
  var itemOverhead = settings.itemOverhead || 0;
  var renderItem = settings.renderItem || escapeHtml;
  var shown = [];
  var hidden = [];
  var used = 0;

  for (var i = 0; i < list.length; i += 1) {
    var cost = textOf(list[i]).length + separator.length + itemOverhead;
    /* The first item always shows, so a lone value never hides behind its own
       "+ 1 more"; the overflow pill only ever counts genuinely hidden items. */
    var fits = shown.length === 0 || (shown.length < maxItems && used + cost <= charLimit);
    if (!hidden.length && fits) {
      shown.push(renderItem(list[i]));
      used += cost;
    } else {
      hidden.push(renderItem(list[i]));
    }
  }
  if (!hidden.length) {
    return shown.join(separator);
  }
  return '<span class="collapsible" data-collapsible>' +
    shown.join(separator) +
    '<span class="collapsible-extra" data-collapsible-hidden hidden>' +
      (shown.length ? separator : "") + hidden.join(separator) +
    "</span>" + separator +
    collapsiblePill("+ " + hidden.length + " more", "Show fewer") +
  "</span>";
}

/** Single handler: swap the text body or reveal the hidden tail, then relabel. */
function toggleCollapsible(button) {
  var wrapper = button.closest("[data-collapsible]");
  if (!wrapper) {
    return;
  }
  var expanded = button.getAttribute("aria-expanded") === "true";
  if (button.hasAttribute("data-full")) {
    var body = wrapper.querySelector("[data-collapsible-body]");
    if (body) {
      body.textContent = button.getAttribute(expanded ? "data-short" : "data-full") || "";
    }
  }
  var hidden = wrapper.querySelectorAll("[data-collapsible-hidden]");
  for (var i = 0; i < hidden.length; i += 1) {
    hidden[i].hidden = expanded;
  }
  button.setAttribute("aria-expanded", expanded ? "false" : "true");
  button.textContent =
    button.getAttribute(expanded ? "data-more-label" : "data-less-label") || "";
}

/* ------------------------------------------------- lists, tags and badges */
/** Comparison key of one published affiliation: accents folded, case, spacing
    and a trailing ".,;" ignored, exactly like the backend's `normalize_key()`.
    "…, Switzerland." and "…, SWITZERLAND" are one lab, so a list shows it once
    while the stored text is never rewritten. */
function affiliationKey(value) {
  var text = String(value === null || value === undefined ? "" : value);
  if (text.normalize) {
    text = text.normalize("NFD").replace(/[\u0300-\u036f]/g, "");
  }
  return text.replace(/\s+/g, " ").trim().replace(/[.,;]+$/, "").trim().toLowerCase();
}

/** The values whose `affiliationKey()` is new, in their published spelling. */
function uniqueLabels(values) {
  var list = asArray(values);
  var seen = {};
  var kept = [];
  for (var i = 0; i < list.length; i += 1) {
    var key = affiliationKey(list[i]);
    if (key && !seen[key]) {
      seen[key] = true;
      kept.push(list[i]);
    }
  }
  return kept;
}

/** Meta row list: three entries, one single "+ N more" pill, and a value
    published twice under the same `affiliationKey()` shown once. A row that
    holds one over-long value (a 400-character Zenodo affiliation) is prose
    instead, so it shows "Show more" — never both controls at once. */
function metaList(values, emptyText) {
  var list = uniqueLabels(values);
  if (!list.length) {
    return mutedValue(emptyText);
  }
  var single = String(list[0] === null || list[0] === undefined ? "" : list[0]);
  if (list.length === 1 && single.length > SINGLE_VALUE_CHAR_LIMIT) {
    return '<span class="meta-value">' +
      renderCollapsibleText(single, SINGLE_VALUE_CHAR_LIMIT) + "</span>";
  }
  return '<span class="meta-value">' +
    renderCollapsibleItems(list, { maxItems: 3, charLimit: 180 }) +
  "</span>";
}

/** CRIS unit badges of one card: for every matched unit its acronym and the
    parents above it, deepest first (the registry `path` without the EPFL
    root), each acronym once. A record the registry could not map to a unit
    shows no badge at all - its published affiliations stay verbatim in the
    `Labs` row below, and the `External / Unmapped` sidebar option is the only
    place that difference is surfaced. */
function unitBadgeLabels(item) {
  var matches = asArray(item && item.orgunit_matches);
  var labels = [];
  var seen = {};
  var i;
  var j;
  function add(value) {
    var label = String(value == null ? "" : value).trim();
    var key = label.toUpperCase();
    /* The hierarchy root names every EPFL record, so it is never a badge. */
    if (label && key !== ORG_ROOT_ACRONYM && !seen[key]) {
      seen[key] = true;
      labels.push(label);
    }
  }
  for (i = 0; i < matches.length; i += 1) {
    var match = matches[i] || {};
    var chain = asArray(match.path);
    if (!chain.length) {
      /* A bare match entry (no path) still names its unit and its parents. */
      chain = [match.faculty, match.institute, match.acronym];
    }
    for (j = chain.length - 1; j >= 0; j -= 1) {
      add(chain[j]);
    }
  }
  return labels;
}

function renderUnitBadges(item) {
  var labels = unitBadgeLabels(item);
  if (!labels.length) {
    return "";
  }
  return renderCollapsibleItems(labels, {
    maxItems: 4,
    charLimit: 60,
    itemOverhead: 4,
    separator: "",
    renderItem: function (label) {
      return filterableBadge(label, "badge-unit", "", uiTip("badges.unit"));
    }
  });
}

function renderFunding(item) {
  var list = asArray(item.funding);
  if (!list.length) {
    return mutedValue("No funding metadata");
  }
  return '<span class="badge-row">' +
    renderCollapsibleItems(list, {
      maxItems: 4,
      charLimit: 200,
      separator: "",
      renderItem: function (label) {
        var isOrd = /open research data|ord\b|flagship|programme/i.test(String(label));
        return filterableBadge(
          label,
          "badge-grant",
          isOrd ? "is-ord" : "",
          isOrd ? uiTip("badges.grantOrd") : ""
        );
      }
    }) +
  "</span>";
}

/** Bottom keyword row: chips fill the row before one "+ N more" pill appears. */
function renderKeywords(item) {
  return renderCollapsibleItems(item.keywords, {
    maxItems: 12,
    charLimit: 125,
    itemOverhead: 4,
    separator: "",
    renderItem: function (value) {
      return tagButton(value, "keyword-chip");
    }
  });
}

function renderFiles(item) {
  var files = item.file_summary || {};
  var count = Number(files.count || 0);
  if (!count) {
    return mutedValue("File metadata not exposed");
  }
  var bits = [count + (count === 1 ? " file" : " files")];
  if (files.total_human) {
    bits.push(files.total_human);
  }
  var extensions = asArray(files.extensions);
  if (extensions.length) {
    bits.push("." + extensions.join(", ."));
  }
  return '<span class="meta-value">' + escapeHtml(bits.join(" \u00b7 ")) + "</span>";
}

function renderCodeRepo(item) {
  var url = safeUrl(item.code_repo);
  if (!url) {
    return mutedValue("No linked repository");
  }
  return '<span class="meta-value"><a href="' + escapeHtml(url) +
    '" target="_blank" rel="noopener noreferrer">' +
    escapeHtml(String(item.code_repo).replace(/^https?:\/\//, "")) +
    "</a></span>";
}

function renderAccess(item) {
  var bits = [];
  if (item.access_rights) {
    bits.push(String(item.access_rights));
  }
  var licenseUrl = safeUrl(item.license);
  if (licenseUrl) {
    bits.push(licenseUrl.replace(/^https?:\/\/(www\.)?/, ""));
  } else if (item.license) {
    bits.push(String(item.license));
  }
  if (!bits.length) {
    return mutedValue("Not published");
  }
  return '<span class="meta-value">' + escapeHtml(bits.join(" \u00b7 ")) + "</span>";
}

function renderDates(item) {
  var bits = [];
  if (item.publication_date) {
    bits.push("Published " + escapeHtml(item.publication_date));
  }
  if (item.created_date && item.created_date !== item.publication_date) {
    /* "Indexed" is the only non-obvious word of the row: it carries the tip. */
    bits.push('<span class="detail-indexed"' +
      uiTooltipAttr(uiTip("columns.date")) + ">Indexed " +
      escapeHtml(item.created_date) + "</span>");
  }
  if (!bits.length) {
    return mutedValue("Date not published");
  }
  return '<span class="meta-value date-value">' + bits.join(" \u00b7 ") + "</span>";
}


/* Consortium papers list 100+ authors: six inline, then "+ N more". The middle
   dot separator keeps each "Lastname, Firstname" pair readable. */
function renderAuthors(item) {
  var authors = asArray(item.authors);
  if (!authors.length) {
    return mutedValue("Not listed");
  }
  return '<span class="meta-value">' +
    renderCollapsibleItems(authors, { maxItems: 6, separator: " \u00b7 " }) +
  "</span>";
}

function renderCard(item) {
  var type = item.resource_type || item.resource_class || "Other";
  var syncBadge = "";
  if (item.sync_status === "new") {
    syncBadge = '<span class="badge badge-new"' +
      uiTooltipAttr(uiTip("badges.syncNew")) + ">NEW</span>";
  } else if (item.sync_status === "updated") {
    syncBadge = '<span class="badge badge-updated"' +
      uiTooltipAttr(uiTip("badges.syncUpdated")) + ">UPDATED</span>";
  }

  var recordUrl = safeUrl(item.url);
  var doiUrl = item.doi ? safeUrl("https://doi.org/" + item.doi) : "";
  var codeUrl = safeUrl(item.code_repo);

  var merged = isMergedRecord(item);
  var identifier = String(item.doi || item.canonical_id || item.source_id || "");
  /* A 10.5075/epfl.* handle DOI resolves to the same page the Record link opens. */
  var doiIsDuplicate = !merged && isInfoscienceDoi(item.doi) && isInfoscienceUrl(recordUrl);
  var zenodoUrl = merged ? doiUrl : "";

  var keywordHtml = renderKeywords(item);

  var abstract = item.abstract
    ? '<p class="card-abstract">' +
      renderCollapsibleText(item.abstract, ABSTRACT_CHAR_LIMIT) + "</p>"
    : "";

  return '<article class="dataset-card' +
    (item.sync_status === "new" ? " is-new" : "") +
    (item.sync_status === "updated" ? " is-updated" : "") + '">' +
    '<div class="card-badges">' +
      '<span class="badge badge-type">' + escapeHtml(type) + "</span>" +
      '<span class="badge badge-source">' + escapeHtml(sourceLabel(item)) + "</span>" +
      renderUnitBadges(item) +
      syncBadge +
    "</div>" +
    '<h3 class="card-title">' +
      (recordUrl
        ? '<a href="' + escapeHtml(recordUrl) + '" target="_blank" rel="noopener noreferrer">' +
          escapeHtml(item.title || "Untitled record") + "</a>"
        : escapeHtml(item.title || "Untitled record")) +
    "</h3>" +
    '<div class="card-meta">' +
      metaRow("Authors", renderAuthors(item)) +
      metaRow("PI / Lab head", metaList(item.unit_managers, "Not published")) +
      metaRow("Labs", metaList(item.affiliations, "Not mapped to an EPFL unit")) +
      metaRow("Parent units", metaList(item.parent_orgs, "Not reported")) +
      metaRow("Funding", renderFunding(item)) +
    "</div>" +
    abstract +
    '<div class="card-details">' +
      '<div class="detail">' +
        '<span class="detail-label">Date</span>' +
        renderDates(item) + "</div>" +
      '<div class="detail">' +
        '<span class="detail-label">Access / licence</span>' +
        renderAccess(item) + "</div>" +
      '<div class="detail">' +
        '<span class="detail-label">Files</span>' +
        renderFiles(item) + "</div>" +
      '<div class="detail">' +
        '<span class="detail-label">Code</span>' +
        renderCodeRepo(item) + "</div>" +
    "</div>" +
    (keywordHtml ? '<div class="card-keywords">' + keywordHtml + "</div>" : "") +
    '<div class="card-footer">' +
      (identifier
        ? '<button type="button" class="card-id" data-copy="' + escapeHtml(identifier) + '"' +
          uiTooltipAttr(uiTip("actions.copyId")) +
          ">" + escapeHtml(identifier) + "</button>"
        : "") +
      '<span class="card-links">' +
        renderPreviewTrigger(item) +
        (recordUrl
          ? '<a href="' + escapeHtml(recordUrl) +
            '" target="_blank" rel="noopener noreferrer">Record</a>'
          : "") +
        (doiUrl && !doiIsDuplicate && !merged
          ? '<a href="' + escapeHtml(doiUrl) +
            '" target="_blank" rel="noopener noreferrer">DOI</a>'
          : "") +
        (zenodoUrl
          ? '<a href="' + escapeHtml(zenodoUrl) +
            '" target="_blank" rel="noopener noreferrer">Zenodo</a>'
          : "") +
        (codeUrl
          ? '<a href="' + escapeHtml(codeUrl) +
            '" target="_blank" rel="noopener noreferrer">Repository</a>'
          : "") +
      "</span>" +
    "</div>" +
    "</article>";
}


function renderCards(items) {
  /* The cards are rebuilt from scratch: the element a tooltip points at is
     about to disappear, so the popover goes first. */
  uiTooltipHide();
  if (!items.length) {
    els.datasetList.innerHTML = "";
    els.emptyState.hidden = false;
    if (!state.items.length) {
      els.emptyTitle.textContent = "No harvested records yet";
      els.emptyCopy.textContent =
        "Pick a window on the left and run the scraper to pull live research " +
        "outputs from Infoscience and the Zenodo EPFL community.";
    } else {
      els.emptyTitle.textContent = "No records match the current filters";
      els.emptyCopy.textContent =
        "Widen the date window, clear the search box, or switch off one of the " +
        "refinement toggles to see more records.";
    }
    return;
  }

  els.emptyState.hidden = true;
  var html = "";
  for (var i = 0; i < items.length; i += 1) {
    html += renderCard(items[i]);
  }
  els.datasetList.innerHTML = html;
}

/* ----------------------------------------------------------------- exports */
var CSV_COLUMNS = [
  ["canonical_id", function (item) { return item.canonical_id; }],
  ["title", function (item) { return item.title; }],
  ["resource_type", function (item) { return item.resource_type; }],
  ["resource_class", function (item) { return item.resource_class; }],
  ["source", function (item) { return item.source; }],
  ["sync_status", function (item) { return item.sync_status; }],
  ["doi", function (item) { return item.doi; }],
  ["publication_date", function (item) { return item.publication_date; }],
  ["created_date", function (item) { return item.created_date; }],
  ["window_date", function (item) { return item.window_date; }],
  ["authors", function (item) { return asArray(item.authors); }],
  ["unit_managers", function (item) { return asArray(item.unit_managers); }],
  ["affiliations", function (item) { return asArray(item.affiliations); }],
  ["parent_orgs", function (item) { return asArray(item.parent_orgs); }],
  ["funding", function (item) { return asArray(item.funding); }],
  ["keywords", function (item) { return asArray(item.keywords); }],
  ["license", function (item) { return item.license; }],
  ["access_rights", function (item) { return item.access_rights; }],
  ["code_repo", function (item) { return item.code_repo; }],
  ["url", function (item) { return item.url; }],
  ["file_count", function (item) {
    return (item.file_summary || {}).count || 0;
  }],
  ["file_size", function (item) {
    return (item.file_summary || {}).total_human || "";
  }],
  ["file_extensions", function (item) {
    return asArray((item.file_summary || {}).extensions);
  }]
];

function csvEscape(value) {
  if (value === null || value === undefined) {
    return "";
  }
  var text = Array.isArray(value) ? value.join("; ") : String(value);
  text = text.replace(/\r?\n/g, " ").trim();
  if (/[",]/.test(text)) {
    text = '"' + text.replace(/"/g, '""') + '"';
  }
  return text;
}

function exportStamp() {
  var now = new Date();
  return toIsoDate(now) + "-" + pad2(now.getHours()) + pad2(now.getMinutes());
}

function downloadFile(filename, content, mimeType) {
  var blob = new Blob([content], { type: mimeType + ";charset=utf-8" });
  var url = URL.createObjectURL(blob);
  var link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.setTimeout(function () {
    URL.revokeObjectURL(url);
  }, 1500);
}

function exportCsv() {
  var rows = filterItems();
  if (!rows.length) {
    flashStatus("Nothing to export", "warn", 5000);
    return;
  }

  var lines = [CSV_COLUMNS.map(function (column) { return csvEscape(column[0]); }).join(",")];
  for (var i = 0; i < rows.length; i += 1) {
    var cells = CSV_COLUMNS.map(function (column) {
      return csvEscape(column[1](rows[i]));
    });
    lines.push(cells.join(","));
  }

  downloadFile("enac-harvest-" + exportStamp() + ".csv", lines.join("\r\n"), "text/csv");
  appendLogLine("INFO", "CSV export: " + rows.length + " rows");
  flashStatus("CSV exported (" + rows.length + " rows)", "ready", 6000);
}

function exportJsonFile() {
  var rows = filterItems();
  if (!rows.length) {
    flashStatus("Nothing to export", "warn", 5000);
    return;
  }

  var items = rows.map(function (item) {
    var copy = Object.assign({}, item);
    delete copy._search;
    return copy;
  });

  var payload = {
    generated_at: new Date().toISOString(),
    filter: state.activeFilter,
    window: {
      mode: state.windowMode,
      date_from: state.dateFrom || null,
      date_to: state.dateTo || null
    },
    toggles: state.toggles,
    count: items.length,
    items: items
  };

  downloadFile(
    "enac-harvest-" + exportStamp() + ".json",
    JSON.stringify(payload, null, 2),
    "application/json"
  );
  appendLogLine("INFO", "JSON export: " + items.length + " records");
  flashStatus("JSON exported (" + items.length + " records)", "ready", 6000);
}

/* ------------------------------------------------------------------ startup */
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}


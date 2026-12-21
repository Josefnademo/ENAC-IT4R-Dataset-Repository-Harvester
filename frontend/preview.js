/* ==========================================================================
   In-browser data preview ("surcouche").

   One record, one active file at a time. This module owns the overlay state,
   the on-demand file inventory, the renderers (table, chart, ZIP listing with
   clickable members, Markdown, PDF, GeoJSON map) and the in-session payload
   cache. It is loaded before app.js, so it only calls the global helpers that
   file defines (escapeHtml, asArray, safeUrl, state) at runtime, never at parse
   time. No build step, no framework, no external chart or Markdown library.
   ========================================================================== */
"use strict";

/* Payloads are cached per URL + inner path for the whole browser session, so
   closing the modal, switching files or leaving a ZIP member is instantaneous. */
var MAX_PREVIEW_CACHE = 40;
var PREVIEW_CHART_MAX_POINTS = 100;
/* Core formats used only until /api/data delivers the backend registry. */
var FALLBACK_PREVIEW_EXTENSIONS = [
  ".csv", ".tsv", ".xlsx", ".ipynb", ".json", ".geojson", ".txt", ".md", ".rst",
  ".yml", ".yaml", ".toml", ".py", ".sh", ".js", ".ts", ".pdf", ".zip",
  ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz",
  ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".tif", ".tiff",
  ".mp4", ".webm", ".mov"
];
/* Data archives spelled with two dots: the whole suffix names the handler. */
var PREVIEW_COMPOUND_EXTENSIONS = [".tar.gz", ".tar.bz2", ".tar.xz"];
/* Coordinate and date detection shared by the Profile and Map views. */
var PREVIEW_LAT_RE = /^lat(itude)?$/i;
var PREVIEW_LON_RE = /^lon(g|gitude)?$|^lng$/i;
var PREVIEW_DATE_RE = /^\d{4}-\d{2}-\d{2}/;
/* A PDF extracted from a ZIP is shown through a Blob URL that must be revoked. */
var previewObjectUrl = null;
/* Molecular structures: the backend sends them as bounded text and the overlay
   draws the same payload in 3D through 3Dmol.js. */
var PREVIEW_STRUCTURE_EXTENSIONS = [".xyz", ".pdb", ".cif"];
/* 3dmol.org answers HTTP 403 to non-browser user agents; jsDelivr serves the
   published npm build (3dmol 3.0.0, verified HTTP 200) which still assigns
   window.$3Dmol with createViewer. The version is pinned: an unpinned package
   path would silently swap the renderer under the WebGL guards below. */
var PREVIEW_3DMOL_URL = "https://cdn.jsdelivr.net/npm/3dmol@3.0.0/build/3Dmol-min.js";
var PREVIEW_STRUCTURE_MAX_ELEMENTS = 8;
/* A GeoJSON in a foreign CRS is listed as a property table, not mapped. */
var PREVIEW_GEOJSON_PROPERTY_ROWS = 100;
var PREVIEW_STRUCTURE_STYLES = [
  { value: "ballstick", label: "Ball & Stick" },
  { value: "sphere", label: "Spacefill" },
  { value: "line", label: "Line" }
];

var previewState = {
  item: null,
  entries: [],
  index: 0,
  view: "",
  payload: null,
  entry: null,
  chartX: null,
  chartY: null,
  chartType: null,
  logY: false,
  token: 0,
  map: null,
  structureStyle: null
};
var previewEls = {};
var previewCache = new Map();
var leafletPromise = null;
var structureLibraryPromise = null;
var structureViewer = null;

/* --------------------------------------------------------------- bootstrap */
function initPreview() {
  previewEls = {
    modal: document.getElementById("preview-modal"),
    title: document.getElementById("preview-title"),
    fileField: document.getElementById("preview-file-field"),
    file: document.getElementById("preview-file"),
    size: document.getElementById("preview-size"),
    download: document.getElementById("preview-download"),
    body: document.getElementById("preview-body"),
    close: document.getElementById("preview-close")
  };
  if (!previewEls.modal || !previewEls.body) {
    return;
  }

  previewEls.modal.addEventListener("click", function (event) {
    if (event.target.closest("[data-preview-close]")) {
      closePreview();
    }
  });
  previewEls.file.addEventListener("change", function () {
    loadPreviewFile(Number(previewEls.file.value) || 0, "");
  });
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && !previewEls.modal.hidden) {
      closePreview();
    }
  });

  /* ZIP members, breadcrumb, Markdown toggle and table/chart toggle all
     re-render from the already fetched payload: no extra network call. */
  previewEls.body.addEventListener("click", function (event) {
    if (event.target.closest("[data-preview-back]")) {
      loadPreviewFile(previewState.index, "");
      return;
    }
    var inner = event.target.closest("[data-zip-inner]");
    if (inner) {
      loadPreviewFile(previewState.index, inner.getAttribute("data-zip-inner"));
      return;
    }
    var markdownView = event.target.closest("[data-md-view]");
    if (markdownView) {
      previewState.view = markdownView.getAttribute("data-md-view") === "raw" ? "md-raw" : "";
      renderPreviewPayload(previewState.payload, previewState.entry);
      return;
    }
    var tableView = event.target.closest("[data-table-view]");
    if (tableView) {
      previewState.view = tableView.getAttribute("data-table-view") || "";
      renderPreviewPayload(previewState.payload, previewState.entry);
      return;
    }
    var structureView = event.target.closest("[data-structure-view]");
    if (structureView) {
      previewState.view = structureView.getAttribute("data-structure-view") === "raw"
        ? "structure-raw"
        : "";
      renderPreviewPayload(previewState.payload, previewState.entry);
      return;
    }
    var geojsonView = event.target.closest("[data-geojson-view]");
    if (geojsonView) {
      previewState.view = geojsonView.getAttribute("data-geojson-view") === "raw"
        ? "geojson-raw"
        : "";
      renderPreviewPayload(previewState.payload, previewState.entry);
    }
  });
  previewEls.body.addEventListener("change", function (event) {
    var axis = event.target.closest("[data-chart-axis]");
    if (axis) {
      if (axis.getAttribute("data-chart-axis") === "x") {
        previewState.chartX = Number(axis.value);
      } else {
        previewState.chartY = Number(axis.value);
      }
      renderPreviewPayload(previewState.payload, previewState.entry);
      return;
    }
    var chartType = event.target.closest("[data-chart-type]");
    if (chartType) {
      previewState.chartType = chartType.value === "scatter" ? "scatter" : "line";
      renderPreviewPayload(previewState.payload, previewState.entry);
      return;
    }
    var logToggle = event.target.closest("[data-chart-log]");
    if (logToggle) {
      previewState.logY = !!logToggle.checked;
      renderPreviewPayload(previewState.payload, previewState.entry);
      return;
    }
    var structureStyle = event.target.closest("[data-structure-style]");
    if (structureStyle) {
      previewState.structureStyle = structureStyle.value;
      applyPreviewStructureStyle(); /* restyle in place: no re-render */
    }
  });
}

/* ------------------------------------------------- record and file inventory */
/** Stable record key used by the card trigger (canonical_id is always set). */
function previewKey(item) {
  return String((item && (item.canonical_id || item.source_id || item.url)) || "");
}

/** Files that carry a direct download URL and can therefore be previewed. */
function previewEntries(item) {
  var files = (item && item.file_summary) || {};
  var entries = asArray(files.entries);
  var usable = [];
  for (var i = 0; i < entries.length; i += 1) {
    if (entries[i] && safeUrl(entries[i].url)) {
      usable.push(entries[i]);
    }
  }
  return usable;
}

/** Older cached rows only know the file count; they still open the overlay. */
function canPreview(item) {
  var files = (item && item.file_summary) || {};
  return previewEntries(item).length > 0 || Number(files.count || 0) > 0;
}

/** Priority ladder for the file opened first: narrative, then data, then media.
    Index 0 of the upstream inventory is often a multi-gigabyte archive, which
    tells the visitor nothing about the dataset. */
function pickDefaultPreviewIndex(entries) {
  var ladder = [
    function (ext, name) { return ext === ".md" && /readme/i.test(name); },
    function (ext) { return ext === ".md"; },
    function (ext) { return ext === ".geojson"; },
    function (ext) { return ext === ".csv" || ext === ".tsv" || ext === ".xlsx"; },
    function (ext) { return ext === ".ipynb"; },
    function (ext) { return ext === ".json"; },
    function (ext) {
      return ext === ".png" || ext === ".jpg" || ext === ".jpeg" ||
        ext === ".gif" || ext === ".webp" || ext === ".svg" ||
        ext === ".tif" || ext === ".tiff";
    },
    function (ext) { return ext === ".mp4" || ext === ".webm" || ext === ".mov"; },
    function (ext) { return ext === ".pdf"; },
    function (ext) {
      return ext === ".zip" || ext === ".tar" || ext === ".tar.gz" ||
        ext === ".tgz" || ext === ".tar.bz2" || ext === ".tbz2" ||
        ext === ".tar.xz" || ext === ".txz";
    },
    function (ext) { return ext === ".txt"; }
  ];
  for (var step = 0; step < ladder.length; step += 1) {
    for (var i = 0; i < entries.length; i += 1) {
      var name = String((entries[i] && entries[i].key) || "");
      if (name && name.slice(-1) !== "/" && ladder[step](previewExtension(name), name)) {
        return i;
      }
    }
  }
  return 0;
}

/** Card footer trigger: only exists when the record reports files to inspect. */
function renderPreviewTrigger(item) {
  if (!canPreview(item)) {
    return "";
  }
  return '<button type="button" class="preview-link" data-preview-id="' +
    escapeHtml(previewKey(item)) +
    '" title="Inspect the record files in the browser without downloading them">' +
    "Preview Data</button>";
}

/** Card click delegate: resolve the record by its stable key, then open it. */
function openPreviewByKey(key) {
  for (var i = 0; i < state.items.length; i += 1) {
    if (previewKey(state.items[i]) === key) {
      openPreview(state.items[i]);
      return;
    }
  }
}

/** Shared by the cached and the on-demand flow: fill the file ``<select>``. */
function populatePreviewSelect(entries) {
  previewEls.file.innerHTML = "";
  for (var i = 0; i < entries.length; i += 1) {
    var option = document.createElement("option");
    option.value = String(i);
    option.textContent = entries[i].key +
      (entries[i].size_human ? " \u00b7 " + entries[i].size_human : "");
    previewEls.file.appendChild(option);
  }
  previewEls.file.disabled = entries.length < 2;
  previewEls.fileField.hidden = entries.length === 0;
}

/** Cache a resolved inventory in memory so reopening the modal is instant. */
function cachePreviewInventory(item, fileSummary) {
  item.file_summary = fileSummary;
  var key = previewKey(item);
  for (var i = 0; i < state.items.length; i += 1) {
    if (state.items[i] !== item && previewKey(state.items[i]) === key) {
      state.items[i].file_summary = fileSummary;
    }
  }
}


async function openPreview(item) {
  if (!item || !previewEls.modal) {
    return;
  }
  /* Never inherit the view toggle or payload of a previously opened record. */
  previewState.view = "";
  previewState.payload = null;
  previewState.entry = null;
  var entries = previewEntries(item);
  previewState.item = item;
  previewState.entries = entries;
  previewState.index = pickDefaultPreviewIndex(entries);
  var token = (previewState.token += 1);
  destroyPreviewMap();

  previewEls.title.textContent = item.title || "Untitled record";
  previewEls.modal.hidden = false;
  document.body.classList.add("preview-open");
  previewEls.size.textContent = "";
  previewEls.download.hidden = true;
  populatePreviewSelect(entries);
  previewEls.close.focus();

  if (entries.length) {
    loadPreviewFile(previewState.index, "");
    return;
  }

  /* Rows harvested before the preview feature only know the file count: ask
     the backend to resolve the inventory and cache it in SQLite. */
  previewEls.body.innerHTML =
    '<div class="preview-loading">Loading file list from repository\u2026</div>';
  try {
    var response = await fetch(
      "/api/record-files?id=" + encodeURIComponent(previewKey(item)),
      { cache: "no-store" }
    );
    var payload = await response.json();
    if (token !== previewState.token) {
      return;
    }
    if (!response.ok) {
      throw new Error(payload.detail || payload.error || "HTTP " + response.status);
    }
    cachePreviewInventory(item, payload.file_summary || {});
    entries = previewEntries(item);
    previewState.entries = entries;
    previewState.index = pickDefaultPreviewIndex(entries);
    populatePreviewSelect(entries);
    if (!entries.length) {
      previewEls.body.innerHTML =
        '<div class="preview-notice">No downloadable files are attached to this record.</div>';
      return;
    }
    loadPreviewFile(previewState.index, "");
  } catch (error) {
    if (token !== previewState.token) {
      return;
    }
    previewEls.body.innerHTML =
      '<div class="preview-notice is-error">Cannot load the file list: ' +
      escapeHtml(error.message) + "</div>";
  }
}

function closePreview() {
  if (!previewEls.modal || previewEls.modal.hidden) {
    return;
  }
  previewState.token += 1;
  previewState.item = null;
  previewState.entries = [];
  destroyPreviewMap();
  destroyPreviewStructure();
  releasePreviewPdf();
  previewEls.modal.hidden = true;
  previewEls.body.innerHTML = "";
  document.body.classList.remove("preview-open");
}

/* --------------------------------------------------------------- file cache */
function previewCacheKey(url, inner) {
  return String(url || "") + "::" + String(inner || "");
}

function previewCacheGet(url, inner) {
  return previewCache.get(previewCacheKey(url, inner));
}

function previewCacheSet(url, inner, payload) {
  var key = previewCacheKey(url, inner);
  if (previewCache.has(key)) {
    previewCache.delete(key); /* refresh recency */
  }
  previewCache.set(key, payload);
  while (previewCache.size > MAX_PREVIEW_CACHE) {
    previewCache.delete(previewCache.keys().next().value);
  }
}

/* -------------------------------------------------------------- file loader */
/** Load one file of the current record; ``innerPath`` names a ZIP member. */
async function loadPreviewFile(index, innerPath) {
  var entries = previewState.entries;
  if (!entries.length) {
    return;
  }
  if (index < 0 || index >= entries.length) {
    index = 0;
  }
  var entry = entries[index];
  var url = safeUrl(entry.url);
  var inner = innerPath ? String(innerPath) : "";
  var token = (previewState.token += 1);
  previewState.index = index;
  previewState.view = "";
  previewState.payload = null;
  previewState.entry = entry;
  previewState.chartX = null;
  previewState.chartY = null;
  previewState.chartType = null;
  previewState.logY = false;
  previewState.structureStyle = null;
  destroyPreviewMap();
  destroyPreviewStructure();
  releasePreviewPdf();

  previewEls.file.value = String(index);
  previewEls.size.textContent = inner ? "" : (entry.size_human || "");
  previewEls.download.href = url || "#";
  previewEls.download.hidden = !url;

  var cached = previewCacheGet(url, inner);
  if (cached) {
    renderPreviewPayload(cached, entry);
    return;
  }

  previewEls.body.innerHTML = '<div class="preview-loading">Fetching ' +
    escapeHtml(inner || entry.key) + "\u2026</div>";

  var params = new URLSearchParams();
  params.set("url", entry.url);
  params.set("name", entry.key || "");
  if (inner) {
    params.set("inner", inner);
  }
  try {
    var response = await fetch("/api/preview?" + params.toString(), { cache: "no-store" });
    var payload = await response.json();
    if (token !== previewState.token) {
      return;
    }
    if (!response.ok) {
      throw new Error(payload.detail || payload.error || "HTTP " + response.status);
    }
    previewCacheSet(url, inner, payload);
    renderPreviewPayload(payload, entry);
  } catch (error) {
    if (token !== previewState.token) {
      return;
    }
    previewEls.body.innerHTML = '<div class="preview-notice is-error">Preview unavailable: ' +
      escapeHtml(error.message) + "</div>" + renderPreviewDownloadHint(entry);
  }
}

function renderPreviewDownloadHint(entry) {
  var url = safeUrl(entry && entry.url);
  if (!url) {
    return "";
  }
  return '<p class="preview-status"><a href="' + escapeHtml(url) +
    '" target="_blank" rel="noopener noreferrer">Download the original file</a> ' +
    "to inspect it locally.</p>";
}

function prettyJson(value) {
  try {
    return JSON.stringify(value, null, 2);
  } catch (error) {
    return String(value);
  }
}

/* --------------------------------------------------------------- renderers */
function renderPreviewPayload(payload, entry) {
  previewState.payload = payload;
  previewState.entry = entry;

  var kind = String((payload && payload.kind) || "unsupported");
  /* A molecular structure is a text payload the overlay also draws in 3D. */
  var structure = kind === "text" ? previewStructureExtension(payload, entry) : "";
  /* Parsed once here: the 3D mount below reuses this model. */
  var structureModel = structure
    ? previewStructureModel(payload.content, structure, !!payload.truncated)
    : null;
  var html = "";
  if (kind === "table") {
    html = renderPreviewTable(payload, entry);
  } else if (kind === "geojson") {
    html = renderPreviewGeojsonShell(payload);
  } else if (kind === "zip") {
    html = renderPreviewZip(payload);
  } else if (kind === "json" || kind === "text") {
    html = structure
      ? renderPreviewStructure(payload, entry, structure, structureModel)
      : renderPreviewCode(payload, entry);
  } else if (kind === "pdf") {
    html = renderPreviewPdf(payload, entry);
  } else if (kind === "image") {
    html = renderPreviewImage(payload, entry);
  } else if (kind === "tiff") {
    html = renderPreviewTiff(payload, entry);
  } else if (kind === "video") {
    html = renderPreviewVideo(payload, entry);
  } else {
    html = renderPreviewUnsupported(payload, entry);
  }

  destroyPreviewStructure(); /* the old canvas leaves the DOM below */
  var innerPath = String((payload && payload.inner_path) || "");
  previewEls.body.innerHTML =
    (innerPath ? renderPreviewInnerBar(entry, innerPath) : "") + html;

  if (kind === "table") {
    bindPreviewTableFilter();
    if (previewState.view === "map") {
      mountPreviewMap(previewTableGeojson(payload));
    }
  } else if (kind === "geojson") {
    if (!(payload && payload.unsupported_crs)) {
      mountPreviewMap(payload.geojson); /* a foreign CRS is listed, never mapped */
    }
  } else if (kind === "zip") {
    bindPreviewZipFilter();
  } else if (structure && previewState.view !== "structure-raw") {
    mountPreviewStructure(payload, structure, structureModel);
  }
}

/** Breadcrumb shown above a file extracted from a ZIP: one click back. */
function renderPreviewInnerBar(entry, innerPath) {
  var archive = String((entry && entry.key) || "archive");
  return '<div class="preview-inner-bar">' +
    '<button type="button" class="preview-back" data-preview-back>' +
      "\u2190 Back to " + escapeHtml(archive) + " contents</button>" +
    '<span class="preview-inner-path" title="' + escapeHtml(innerPath) + '">' +
      escapeHtml(innerPath) + "</span>" +
  "</div>";
}

/** Tabular payload: Table (default), Profile, Chart and Map over the loaded
    rows, whatever the container (CSV, TSV or XLSX spreadsheet). */
function renderPreviewTable(payload, entry) {
  var columns = asArray(payload.columns);
  var rows = asArray(payload.rows);
  if (!columns.length) {
    return '<div class="preview-banner">The file is empty or has no readable header row.</div>' +
      renderPreviewDownloadHint(entry);
  }

  var numeric = previewNumericColumns(columns, rows);
  var views = [{ value: "", label: "Table" }, { value: "profile", label: "Profile" }];
  if (numeric.length > 0 && rows.length >= 2) {
    views.push({ value: "chart", label: "Chart" });
  }
  if (previewCoordinateColumns(columns, numeric, rows)) {
    views.push({ value: "map", label: "Map" });
  }
  var view = previewViewState(views);

  var banner = payload.truncated
    ? "Bounded preview: the first 100 rows of a partial read. Download the original file for the complete dataset."
    : "Showing all " + rows.length + " row(s).";
  if (payload.sheet_name) {
    banner += " Worksheet: " + payload.sheet_name + ".";
  }
  if (payload.headerless) {
    banner += " No header row detected: column names were generated from the data.";
  }

  var tools = '<div class="preview-tools">' + renderPreviewViewToggle(views, view);
  if (view === "chart") {
    tools += renderPreviewChartControls(columns, rows);
  } else if (view === "") {
    tools += '<input type="search" id="preview-row-filter" class="preview-filter-input" ' +
      'placeholder="Filter rows\u2026" aria-label="Filter table rows">' +
      '<span class="preview-filter-count" id="preview-row-count"></span>';
  }
  tools += "</div>";

  var body;
  if (view === "profile") {
    body = renderPreviewProfile(columns, rows);
  } else if (view === "chart") {
    body = renderPreviewChart(columns, rows);
  } else if (view === "map") {
    body = renderPreviewTabularMapShell(columns, rows);
  } else {
    body = renderPreviewTableBody(columns, rows);
  }
  return '<div class="preview-banner">' + escapeHtml(banner) + "</div>" + tools + body;
}

/** Keep the current tab only while it is still offered for this payload. */
function previewViewState(views) {
  for (var i = 0; i < views.length; i += 1) {
    if (views[i].value === previewState.view) {
      return previewState.view;
    }
  }
  previewState.view = "";
  return "";
}

/** Pill group shared by every tabular view. */
function renderPreviewViewToggle(views, active) {
  var html = '<div class="preview-view-toggle" role="group" ' +
    'aria-label="Table, profile, chart or map">';
  for (var i = 0; i < views.length; i += 1) {
    html += '<button type="button" data-table-view="' + escapeHtml(views[i].value) +
      '" class="' + (views[i].value === active ? "is-active" : "") + '">' +
      escapeHtml(views[i].label) + "</button>";
  }
  return html + "</div>";
}

function renderPreviewTableBody(columns, rows) {
  var head = '<th class="preview-row-num">#</th>';
  for (var c = 0; c < columns.length; c += 1) {
    head += "<th>" + escapeHtml(columns[c]) + "</th>";
  }

  var body = "";
  for (var r = 0; r < rows.length; r += 1) {
    var cells = "";
    var haystack = [];
    for (var k = 0; k < columns.length; k += 1) {
      var value = rows[r][k] === undefined || rows[r][k] === null ? "" : rows[r][k];
      haystack.push(String(value));
      cells += '<td title="' + escapeHtml(value) + '">' + escapeHtml(value) + "</td>";
    }
    body += '<tr data-preview-row data-search="' +
      escapeHtml(haystack.join(" ").toLowerCase()) + '">' +
      '<td class="preview-row-num">' + (r + 1) + "</td>" + cells + "</tr>";
  }

  return '<div class="preview-table-wrap"><table class="preview-table">' +
    "<thead><tr>" + head + "</tr></thead><tbody>" +
    (body || '<tr><td class="preview-empty" colspan="' + (columns.length + 1) +
      '">No data rows</td></tr>') +
    "</tbody></table></div>";
}

function bindPreviewTableFilter() {
  var input = document.getElementById("preview-row-filter");
  var count = document.getElementById("preview-row-count");
  var rows = previewEls.body.querySelectorAll("[data-preview-row]");
  if (!rows.length) {
    return;
  }
  var apply = function () {
    var query = input ? input.value.trim().toLowerCase() : "";
    var shown = 0;
    for (var i = 0; i < rows.length; i += 1) {
      var match = !query ||
        (rows[i].getAttribute("data-search") || "").indexOf(query) !== -1;
      rows[i].hidden = !match;
      if (match) {
        shown += 1;
      }
    }
    if (count) {
      count.textContent = shown + " / " + rows.length + " rows";
    }
  };
  if (input) {
    input.addEventListener("input", apply);
  }
  apply();
}

/* ----------------------------------------------------------- column profile */
/** Type, coverage and a one-line summary for every column of the loaded rows. */
function previewColumnProfiles(columns, rows) {
  var profiles = [];
  for (var c = 0; c < columns.length; c += 1) {
    var seen = 0;
    var numbers = [];
    var texts = [];
    var counts = Object.create(null);
    for (var r = 0; r < rows.length; r += 1) {
      var text = rows[r][c] === null || rows[r][c] === undefined
        ? ""
        : String(rows[r][c]).trim();
      if (!text) {
        continue;
      }
      seen += 1;
      texts.push(text);
      counts[text] = (counts[text] || 0) + 1;
      var number = previewNumber(text);
      if (number !== null) {
        numbers.push(number);
      }
    }
    var name = String(columns[c] === null || columns[c] === undefined ? "" : columns[c]);
    var kind = "text";
    if (seen && numbers.length / seen >= 0.6) {
      kind = previewCoordinateName(name, numbers) ? "coordinate" : "numeric";
    } else if (previewDateShare(texts) >= 0.6) {
      kind = "date";
    }
    profiles.push({
      name: name,
      kind: kind,
      seen: seen,
      missing: rows.length ? Math.round(((rows.length - seen) / rows.length) * 100) : 0,
      summary: previewProfileSummary(kind, numbers, texts, counts)
    });
  }
  return profiles;
}

/** A latitude/longitude column name whose values stay inside its range. */
function previewCoordinateName(name, numbers) {
  var text = String(name || "").trim();
  var latitude = PREVIEW_LAT_RE.test(text);
  var longitude = PREVIEW_LON_RE.test(text);
  if (!latitude && !longitude) {
    return false;
  }
  var limit = latitude ? 90 : 180;
  for (var i = 0; i < numbers.length; i += 1) {
    if (Math.abs(numbers[i]) > limit) {
      return false;
    }
  }
  return numbers.length > 0;
}

function previewDateShare(texts) {
  if (!texts.length) {
    return 0;
  }
  var hits = 0;
  for (var i = 0; i < texts.length; i += 1) {
    if (PREVIEW_DATE_RE.test(texts[i])) {
      hits += 1;
    }
  }
  return hits / texts.length;
}

/** Compact profiling table: the fastest way to triage an unfamiliar dataset. */
function renderPreviewProfile(columns, rows) {
  var profiles = previewColumnProfiles(columns, rows);
  var body = "";
  for (var i = 0; i < profiles.length; i += 1) {
    var profile = profiles[i];
    body += "<tr>" +
      '<td title="' + escapeHtml(profile.name) + '">' + escapeHtml(profile.name) + "</td>" +
      '<td><span class="preview-ext">' + escapeHtml(profile.kind) + "</span></td>" +
      '<td class="preview-amount">' + profile.seen + "</td>" +
      '<td class="preview-amount">' + profile.missing + "%</td>" +
      '<td title="' + escapeHtml(profile.summary) + '">' +
        escapeHtml(profile.summary) + "</td>" +
      "</tr>";
  }
  return '<div class="preview-table-wrap"><table class="preview-table preview-profile-table">' +
    "<thead><tr><th>Column</th><th>Type</th><th>Non-empty</th><th>Missing</th>" +
    "<th>Summary</th></tr></thead><tbody>" +
    (body || '<tr><td class="preview-empty" colspan="5">No column to profile</td></tr>') +
    "</tbody></table></div>" +
    '<p class="preview-status">' + profiles.length + " column(s) profiled over " +
    rows.length + " row(s). Types are inferred from the previewed rows only.</p>";
}


function previewProfileSummary(kind, numbers, texts, counts) {
  if (!texts.length) {
    return "empty";
  }
  if (kind === "numeric" || kind === "coordinate") {
    return previewNumberSummary(numbers);
  }
  if (kind === "date") {
    return previewDateRange(texts);
  }
  return previewValueSummary(texts, counts);
}

function previewNumberSummary(numbers) {
  if (!numbers.length) {
    return "no numeric value";
  }
  var min = numbers[0];
  var max = numbers[0];
  var sum = 0;
  for (var i = 0; i < numbers.length; i += 1) {
    min = Math.min(min, numbers[i]);
    max = Math.max(max, numbers[i]);
    sum += numbers[i];
  }
  return "min " + previewChartNumber(min) + " \u00b7 mean " +
    previewChartNumber(sum / numbers.length) + " \u00b7 max " + previewChartNumber(max);
}

function previewValueSummary(texts, counts) {
  var values = Object.keys(counts);
  values.sort(function (left, right) {
    return counts[right] - counts[left] || (left < right ? -1 : 1);
  });
  var top = [];
  for (var i = 0; i < values.length && i < 2; i += 1) {
    top.push(previewChartLabel(values[i]) + " (" + counts[values[i]] + ")");
  }
  return values.length + " unique \u00b7 top " + top.join(", ");
}

function previewDateRange(texts) {
  var min = "";
  var max = "";
  for (var i = 0; i < texts.length; i += 1) {
    if (!PREVIEW_DATE_RE.test(texts[i])) {
      continue;
    }
    if (!min || texts[i] < min) {
      min = texts[i];
    }
    if (!max || texts[i] > max) {
      max = texts[i];
    }
  }
  return min ? previewChartLabel(min) + " \u2192 " + previewChartLabel(max) : "no date";
}


/* --------------------------------------------------- coordinate detection */
/** Latitude/longitude column pair, or ``null`` when the payload has none.

    Both columns must be numeric and hold at least one plausible pair, so the
    Map tab never appears on a table that cannot be plotted. */
function previewCoordinateColumns(columns, numeric, rows) {
  var lat = -1;
  var lon = -1;
  for (var c = 0; c < columns.length; c += 1) {
    if (numeric.indexOf(c) === -1) {
      continue;
    }
    var name = String(columns[c] === null || columns[c] === undefined ? "" : columns[c]).trim();
    if (lat < 0 && PREVIEW_LAT_RE.test(name)) {
      lat = c;
    } else if (lon < 0 && PREVIEW_LON_RE.test(name)) {
      lon = c;
    }
  }
  if (lat < 0 || lon < 0) {
    return null;
  }
  for (var r = 0; r < rows.length; r += 1) {
    if (previewCoordinatePair(rows[r], lat, lon)) {
      return { lat: lat, lon: lon };
    }
  }
  return null;
}

/** ``[lon, lat]`` of one row, or ``null`` when the cell pair is not usable. */
function previewCoordinatePair(row, lat, lon) {
  var latitude = previewNumber(row[lat]);
  var longitude = previewNumber(row[lon]);
  if (latitude === null || longitude === null) {
    return null;
  }
  if (Math.abs(latitude) > 90 || Math.abs(longitude) > 180) {
    return null;
  }
  return [longitude, latitude];
}

/** GeoJSON built from the previewed rows: one Point per valid coordinate pair,
    with every other column attached as a popup property. */
function previewTableGeojson(payload) {
  var columns = asArray(payload && payload.columns);
  var rows = asArray(payload && payload.rows);
  var coords = previewCoordinateColumns(columns, previewNumericColumns(columns, rows), rows);
  var features = [];
  if (!coords) {
    return { type: "FeatureCollection", features: features };
  }
  for (var r = 0; r < rows.length; r += 1) {
    var pair = previewCoordinatePair(rows[r], coords.lat, coords.lon);
    if (!pair) {
      continue;
    }
    var properties = {};
    for (var c = 0; c < columns.length; c += 1) {
      properties[columns[c]] = rows[r][c] === undefined ? null : rows[r][c];
    }
    features.push({
      type: "Feature",
      geometry: { type: "Point", coordinates: pair },
      properties: properties
    });
  }
  return { type: "FeatureCollection", features: features };
}

/** Map tab shell: reuses the lazy Leaflet loader of the GeoJSON viewer. */
function renderPreviewTabularMapShell(columns, rows) {
  var numeric = previewNumericColumns(columns, rows);
  var coords = previewCoordinateColumns(columns, numeric, rows);
  var collection = previewTableGeojson({ columns: columns, rows: rows });
  var lonName = coords ? columns[coords.lon] : "longitude";
  var latName = coords ? columns[coords.lat] : "latitude";
  return '<div class="preview-map" id="preview-map"></div>' +
    '<p class="preview-status" id="preview-map-status">Plotting ' +
    collection.features.length + " point(s) from " + escapeHtml(String(lonName)) + " / " +
    escapeHtml(String(latName)) + "\u2026</p>";
}


/* ------------------------------------------------------------- quick chart */
function previewNumber(value) {
  if (value === null || value === undefined) {
    return null;
  }
  var text = String(value).trim();
  if (!text) {
    return null;
  }
  var number = Number(text.replace(/,/g, ""));
  return isFinite(number) ? number : null;
}

/** Columns where at least 60% of the non-empty cells parse as finite numbers. */
function previewNumericColumns(columns, rows) {
  var numeric = [];
  for (var c = 0; c < columns.length; c += 1) {
    var seen = 0;
    var parsed = 0;
    for (var r = 0; r < rows.length; r += 1) {
      var value = rows[r][c];
      if (value === null || value === undefined || String(value).trim() === "") {
        continue;
      }
      seen += 1;
      if (previewNumber(value) !== null) {
        parsed += 1;
      }
    }
    if (seen && parsed / seen >= 0.6) {
      numeric.push(c);
    }
  }
  return numeric;
}

/** Resolve the X/Y selects. Y defaults to the last numeric column (usually the
    measurement) and X to the first other column, falling back to the row index. */
function previewChartAxes(columns, numeric) {
  var y = previewState.chartY;
  if (numeric.indexOf(y) === -1) {
    y = numeric[numeric.length - 1];
  }
  var x = previewState.chartX;
  if (x === null || x === undefined) {
    x = -1;
    for (var c = 0; c < columns.length; c += 1) {
      if (c !== y) {
        x = c;
        break;
      }
    }
  }
  if (x >= columns.length) {
    x = -1;
  }
  previewState.chartX = x;
  previewState.chartY = y;
  return { x: x, y: y };
}

/** True when the values strictly increase or strictly decrease in row order.
    Duplicates mean the series is not a function of X, so it is not monotonic. */
function previewStrictlyMonotonic(values) {
  var up = values.length > 1;
  var down = up;
  for (var i = 1; i < values.length; i += 1) {
    if (!(values[i] > values[i - 1])) {
      up = false;
    }
    if (!(values[i] < values[i - 1])) {
      down = false;
    }
  }
  return up || down;
}

/** Line only for a row-ordered or strictly monotonic X, otherwise scatter: a
    non-monotonic X never draws a meaningless zig-zag by default. */
function previewResolvedChartType(xMode, xValues) {
  if (previewState.chartType === "line" || previewState.chartType === "scatter") {
    return previewState.chartType;
  }
  if (xMode !== "value") {
    return "line";
  }
  return previewStrictlyMonotonic(xValues) ? "line" : "scatter";
}

/** Single source of truth shared by the chart controls and the SVG itself. */
function previewChartModel(columns, rows) {
  var numeric = previewNumericColumns(columns, rows);
  var axes = previewChartAxes(columns, numeric);
  var xNumeric = axes.x >= 0 && numeric.indexOf(axes.x) !== -1;
  var series = [];
  for (var r = 0; r < rows.length && series.length < PREVIEW_CHART_MAX_POINTS; r += 1) {
    var source = axes.x >= 0 ? rows[r][axes.x] : "Row " + (r + 1);
    series.push({
      x: xNumeric ? previewNumber(rows[r][axes.x]) : null,
      label: String(source === null || source === undefined ? "" : source),
      y: previewNumber(rows[r][axes.y])
    });
  }
  var xValues = [];
  for (var i = 0; i < series.length; i += 1) {
    if (series[i].x !== null) {
      xValues.push(series[i].x);
    }
  }
  var xMode = "index";
  var xMin = 0;
  var xMax = Math.max(series.length - 1, 0);
  if (xNumeric && xValues.length >= 2) {
    var lowest = Math.min.apply(null, xValues);
    var highest = Math.max.apply(null, xValues);
    if (lowest !== highest) {
      xMode = "value";
      xMin = lowest;
      xMax = highest;
    }
  }
  return {
    numeric: numeric,
    axes: axes,
    series: series,
    xMode: xMode,
    xMin: xMin,
    xMax: xMax,
    type: previewResolvedChartType(xMode, xValues),
    logY: !!previewState.logY
  };
}

/** Axis choosers, chart type and log scale: everything the SVG depends on. */
function renderPreviewChartControls(columns, rows) {
  var model = previewChartModel(columns, rows);
  var axes = model.axes;
  var html = '<span class="preview-axis"><label for="preview-chart-x">X</label>' +
    '<select id="preview-chart-x" data-chart-axis="x">' +
      '<option value="-1"' + (axes.x < 0 ? " selected" : "") + ">Row #</option>";
  for (var c = 0; c < columns.length; c += 1) {
    html += '<option value="' + c + '"' + (c === axes.x ? " selected" : "") + ">" +
      escapeHtml(columns[c]) + "</option>";
  }
  html += '</select></span><span class="preview-axis">' +
    '<label for="preview-chart-y">Y</label>' +
    '<select id="preview-chart-y" data-chart-axis="y">';
  for (var n = 0; n < model.numeric.length; n += 1) {
    html += '<option value="' + model.numeric[n] + '"' +
      (model.numeric[n] === axes.y ? " selected" : "") + ">" +
      escapeHtml(columns[model.numeric[n]]) + "</option>";
  }
  html += "</select></span>" +
    '<span class="preview-axis"><label for="preview-chart-type">Type</label>' +
    '<select id="preview-chart-type" data-chart-type="type">' +
      '<option value="line"' + (model.type === "line" ? " selected" : "") + ">Line</option>" +
      '<option value="scatter"' + (model.type === "scatter" ? " selected" : "") +
        ">Scatter</option>" +
    "</select></span>" +
    '<label class="preview-check"><input type="checkbox" data-chart-log="log"' +
      (model.logY ? " checked" : "") + ">Log Y</label>";
  return html;
}

/** Chart and profile number: three decimals, scientific notation outside the
    comfortable range so 8.3321e-09 never collapses to "0". */
function previewChartNumber(value) {
  var number = Number(value);
  if (!isFinite(number)) {
    return String(value);
  }
  if (number === 0) {
    return "0";
  }
  var magnitude = Math.abs(number);
  if (magnitude >= 10000 || magnitude < 0.001) {
    return number.toExponential(2);
  }
  return String(Math.round(number * 1000) / 1000);
}

function previewChartLabel(text) {
  var value = String(text === null || text === undefined ? "" : text);
  return value.length > 18 ? value.slice(0, 17) + "\u2026" : value;
}

/** Zero-dependency inline SVG plot over the first 100 previewed rows.

    Numeric X values are mapped by their real value, a non-monotonic series
    defaults to a scatter plot, and a line is broken wherever a value is missing
    (or dropped by the log scale) instead of bridging over the hole. */
function renderPreviewChart(columns, rows) {
  var model = previewChartModel(columns, rows);
  var slots = [];
  var omitted = 0;
  for (var s = 0; s < model.series.length; s += 1) {
    var item = model.series[s];
    var usable = item.y !== null && (model.xMode === "index" || item.x !== null);
    if (usable && model.logY && !(item.y > 0)) {
      omitted += 1;
      usable = false;
    }
    slots.push(usable ? item : null);
  }
  var drawn = 0;
  var values = [];
  for (var i = 0; i < slots.length; i += 1) {
    if (!slots[i]) {
      continue;
    }
    drawn += 1;
    values.push(model.logY ? Math.log(slots[i].y) / Math.LN10 : slots[i].y);
  }
  if (drawn < 2) {
    return '<div class="preview-notice">Not enough numeric values to draw a chart.</div>';
  }

  var width = 760;
  var height = 340;
  var left = 78;
  var right = 20;
  var top = 30;
  var bottom = 54;
  var innerWidth = width - left - right;
  var innerHeight = height - top - bottom;
  var yMin = Math.min.apply(null, values);
  var yMax = Math.max.apply(null, values);
  var ySpan = yMax - yMin || 1;
  var xSpan = model.xMax - model.xMin || 1;
  var placed = [];
  for (var p = 0; p < slots.length; p += 1) {
    if (!slots[p]) {
      placed.push(null);
      continue;
    }
    var px = model.xMode === "value"
      ? left + ((slots[p].x - model.xMin) / xSpan) * innerWidth
      : left + (p / Math.max(slots.length - 1, 1)) * innerWidth;
    var plotted = model.logY ? Math.log(slots[p].y) / Math.LN10 : slots[p].y;
    placed.push({
      x: px,
      y: top + innerHeight - ((plotted - yMin) / ySpan) * innerHeight,
      label: slots[p].label,
      value: slots[p].y
    });
  }

  var dots = "";
  var lines = "";
  var run = [];
  var segments = [];
  for (var d = 0; d < placed.length; d += 1) {
    if (!placed[d]) {
      if (run.length) {
        segments.push(run);
        run = [];
      }
      continue;
    }
    run.push(placed[d]);
    dots += '<circle class="preview-chart-dot" cx="' + placed[d].x.toFixed(1) +
      '" cy="' + placed[d].y.toFixed(1) + '" r="3.2"><title>' +
      escapeHtml(previewChartLabel(placed[d].label)) + ": " +
      escapeHtml(previewChartNumber(placed[d].value)) + "</title></circle>";
  }
  if (run.length) {
    segments.push(run);
  }
  if (model.type === "line") {
    for (var g = 0; g < segments.length; g += 1) {
      if (segments[g].length < 2) {
        continue;
      }
      var line = "";
      for (var q = 0; q < segments[g].length; q += 1) {
        line += (q ? " " : "") + segments[g][q].x.toFixed(1) + "," +
          segments[g][q].y.toFixed(1);
      }
      lines += '<polyline class="preview-chart-line" points="' + line + '"></polyline>';
    }
  }

  var grid = "";
  for (var t = 0; t <= 2; t += 1) {
    var ratio = t / 2;
    var gy = top + innerHeight * ratio;
    var tick = model.logY
      ? Math.pow(10, yMax - ySpan * ratio)
      : yMax - ySpan * ratio;
    grid += '<line class="preview-chart-grid" x1="' + left + '" y1="' + gy.toFixed(1) +
      '" x2="' + (width - right) + '" y2="' + gy.toFixed(1) + '"></line>' +
      '<text class="preview-chart-label" x="' + (left - 8) + '" y="' +
      (gy + 4).toFixed(1) + '" text-anchor="end">' +
      escapeHtml(previewChartNumber(tick)) + "</text>";
  }

  var xTicks = [];
  if (model.xMode === "value") {
    xTicks = [
      previewChartNumber(model.xMin),
      previewChartNumber(model.xMin + xSpan / 2),
      previewChartNumber(model.xMax)
    ];
  } else {
    var lastSlot = Math.max(slots.length - 1, 0);
    var picked = [0, Math.floor(lastSlot / 2), lastSlot];
    for (var k = 0; k < picked.length; k += 1) {
      xTicks.push(previewChartLabel(slots[picked[k]] ? slots[picked[k]].label : ""));
    }
  }
  var anchors = ["start", "middle", "end"];
  var xLabels = "";
  for (var m = 0; m < xTicks.length; m += 1) {
    xLabels += '<text class="preview-chart-label" x="' +
      (left + innerWidth * (m / 2)).toFixed(1) + '" y="' +
      (top + innerHeight + 18) + '" text-anchor="' + anchors[m] + '">' +
      escapeHtml(xTicks[m]) + "</text>";
  }

  var yName = String(columns[model.axes.y] || "");
  var xName = model.axes.x >= 0 ? String(columns[model.axes.x] || "") : "row index";
  var yTitle = "Y: " + yName + (model.logY ? " (log10)" : "");
  var xTitle = "X: " + xName + (model.xMode === "value" ? "" : " (row order)");
  var notes = [drawn + " point(s)", model.type === "line" ? "line" : "scatter"];
  if (model.type === "line" && segments.length > 1) {
    notes.push((segments.length - 1) + " gap(s) left unbridged");
  }
  if (omitted) {
    notes.push(omitted + " value(s) omitted by Log Y");
  }
  if (model.series.length < rows.length) {
    notes.push("first " + model.series.length + " row(s)");
  }
  var titles = '<text class="preview-chart-title" x="' + left + '" y="' + (top - 12) + '">' +
      escapeHtml(yTitle) + "</text>" +
    '<text class="preview-chart-title" x="' + (left + innerWidth) + '" y="' +
      (height - 8) + '" text-anchor="end">' + escapeHtml(xTitle) + "</text>";

  return '<div class="preview-chart">' +
    '<svg class="preview-chart-svg" viewBox="0 0 ' + width + " " + height +
      '" role="img" aria-label="' + escapeHtml(yTitle + " against " + xTitle) + '">' +
      grid + lines + dots + xLabels + titles +
    "</svg>" +
    '<p class="preview-status">' + escapeHtml(notes.join(" \u00b7 ")) + "</p>" +
  "</div>";
}


/* --------------------------------------------------------------------- ZIP */
/** Lower-case extension of a path, ignoring dots inside directory names. */
function previewExtension(name) {
  var text = String(name || "");
  var slash = text.lastIndexOf("/");
  for (var i = 0; i < PREVIEW_COMPOUND_EXTENSIONS.length; i += 1) {
    var compound = PREVIEW_COMPOUND_EXTENSIONS[i];
    if (text.length > compound.length + slash + 1 &&
        text.slice(-compound.length).toLowerCase() === compound) {
      return compound; /* run.tar.gz is a TAR archive, never a bare .gz */
    }
  }
  var dot = text.lastIndexOf(".");
  if (dot <= slash || dot === text.length - 1) {
    return "";
  }
  var ext = text.slice(dot).toLowerCase();
  return ext.length <= 16 ? ext : "";
}

/** Previewable tokens come from /api/data (`preview_extensions`), so the backend
    registry stays the single source of truth; the small fallback list only
    covers the first paint, before that payload has arrived. */
function isPreviewableInner(name) {
  var text = String(name || "");
  if (!text || text.slice(-1) === "/") {
    return false;
  }
  var tokens = asArray(state.previewExtensions);
  if (!tokens.length) {
    tokens = FALLBACK_PREVIEW_EXTENSIONS;
  }
  var basename = text.split("/").pop().toLowerCase();
  if (tokens.indexOf(basename) !== -1) {
    return true; /* Makefile, LICENSE, Dockerfile, .gitignore, ... */
  }
  var ext = previewExtension(text);
  return !!ext && tokens.indexOf(ext) !== -1;
}

/** Remote ZIP: central-directory listing whose members can be opened in place. */
function renderPreviewZip(payload) {
  var entries = asArray(payload.entries);
  var total = Number(payload.entry_count || entries.length);
  var rows = "";
  for (var i = 0; i < entries.length; i += 1) {
    var entry = entries[i] || {};
    var name = String(entry.name || "");
    /* The backend resolves `previewable` from the registry; the client-side
       check stays as a fallback for payloads cached before that field existed. */
    var clickable = entry.previewable === undefined
      ? isPreviewableInner(name)
      : !!entry.previewable;
    rows += '<tr data-zip-row data-zip-previewable="' + (clickable ? "1" : "0") +
      '" data-zip-search="' +
      escapeHtml((name + " " + String(entry.ext || "")).toLowerCase()) + '"' +
      (clickable
        ? ' class="preview-zip-row" data-zip-inner="' + escapeHtml(name) + '"'
        : "") + ">" +
      '<td class="preview-row-num">' + (i + 1) + "</td>" +
      '<td title="' + escapeHtml(name) + '">' + escapeHtml(name) + "</td>" +
      "<td>" + (entry.ext
        ? '<span class="preview-ext">' + escapeHtml(entry.ext) + "</span>"
        : "") + "</td>" +
      "<td>" + escapeHtml(entry.size_human || "") + "</td>" +
      '<td class="preview-zip-action">' + (clickable
        ? '<button type="button" class="preview-pill" data-zip-inner="' +
          escapeHtml(name) + '" title="Preview ' + escapeHtml(name) + '">Preview</button>'
        : "") + "</td>" +
      "</tr>";
  }
  var format = String(payload.archive_format || "zip").toUpperCase();
  var partial = !!payload.partial_listing;
  var banner;
  if (partial) {
    banner = "Partial listing of a " + (formatBytes(payload.archive_bytes) || "large") +
      " " + format + " archive: TAR has no central directory, so only the first " +
      (formatBytes(payload.prefix_bytes) || "megabyte") + " of the stream was read " +
      "and the " + entries.length + " member(s) declared at its beginning were " +
      "recovered. Download the original to list and extract the whole archive.";
  } else if (payload.archive_format && payload.archive_format !== "zip") {
    banner = "Archive inspected in memory: this " + format + " has no central directory, " +
      "so the whole file was streamed once under a 25 MB budget and expanded " +
      "without touching the disk. Click Preview on a CSV, XLSX, notebook, JSON, " +
      "text, code, image, TIFF or PDF entry to read just that file.";
  } else {
    banner = "Archive inspected remotely: only the ZIP central directory was read, " +
      "never the whole archive. Click Preview on a CSV, XLSX, notebook, JSON, " +
      "text, code, image, TIFF, video or PDF entry to read just that file.";
  }
  var composition = previewZipSummary(entries);
  if (composition) {
    banner += " Composition: " + composition + ".";
  }
  if (total > entries.length) {
    banner += " Showing the first " + entries.length + " of " + total + " entries.";
  }
  /* A partial listing never holds a previewable entry, so the facet is moot. */
  var facet = partial
    ? '<label class="preview-check" title="A partial listing cannot open a member">' +
      '<input type="checkbox" id="preview-zip-previewable" disabled>Previewable only</label>'
    : '<label class="preview-check"><input type="checkbox" id="preview-zip-previewable">' +
      "Previewable only</label>";
  var tools = '<div class="preview-tools">' +
    '<input type="search" id="preview-zip-filter" class="preview-filter-input" ' +
      'placeholder="Filter by path or extension\u2026" aria-label="Filter archive entries">' +
    facet +
    '<span class="preview-filter-count" id="preview-zip-count"></span>' +
  "</div>";
  return '<div class="preview-banner">' + escapeHtml(banner) + "</div>" + tools +
    '<div class="preview-table-wrap"><table class="preview-table preview-zip-table">' +
      '<thead><tr><th class="preview-row-num">#</th><th>File path</th>' +
      "<th>Extension</th><th>Uncompressed size</th><th>Preview</th></tr></thead><tbody>" +
      (rows || '<tr><td class="preview-empty" colspan="5">The archive is empty</td></tr>') +
    "</tbody></table></div>";
}

/** Extension breakdown of a listing, most frequent first ("180 .csv \u00b7 12 .png"). */
function previewZipSummary(entries) {
  var counts = Object.create(null);
  for (var i = 0; i < entries.length; i += 1) {
    var ext = String((entries[i] && entries[i].ext) || "").trim() || "(no extension)";
    counts[ext] = (counts[ext] || 0) + 1;
  }
  var keys = Object.keys(counts);
  keys.sort(function (left, right) {
    return counts[right] - counts[left] || (left < right ? -1 : 1);
  });
  var parts = [];
  for (var k = 0; k < keys.length && k < 5; k += 1) {
    parts.push(counts[keys[k]] + " " + keys[k]);
  }
  if (keys.length > 5) {
    parts.push("+" + (keys.length - 5) + " more");
  }
  return parts.join(" \u00b7 ");
}

/** Path/extension search plus the "previewable only" facet of an archive. */
function bindPreviewZipFilter() {
  var input = document.getElementById("preview-zip-filter");
  var onlyPreviewable = document.getElementById("preview-zip-previewable");
  var count = document.getElementById("preview-zip-count");
  var rows = previewEls.body.querySelectorAll("[data-zip-row]");
  if (!rows.length) {
    return;
  }
  var apply = function () {
    var query = input ? input.value.trim().toLowerCase() : "";
    var facet = !!(onlyPreviewable && onlyPreviewable.checked);
    var shown = 0;
    for (var i = 0; i < rows.length; i += 1) {
      var match = (!query ||
        (rows[i].getAttribute("data-zip-search") || "").indexOf(query) !== -1) &&
        (!facet || rows[i].getAttribute("data-zip-previewable") === "1");
      rows[i].hidden = !match;
      if (match) {
        shown += 1;
      }
    }
    if (count) {
      count.textContent = shown + " / " + rows.length + " entries";
    }
  };
  if (input) {
    input.addEventListener("input", apply);
  }
  if (onlyPreviewable) {
    onlyPreviewable.addEventListener("change", apply);
  }
  apply();
}


/* ------------------------------------------------------ JSON / text / MD */
/** Byte budget as rendered in a banner: 262144 -> "256 KB", 1048576 -> "1 MB". */
function formatBytes(value) {
  var bytes = Number(value);
  if (!isFinite(bytes) || bytes <= 0) {
    return "";
  }
  var units = ["B", "KB", "MB", "GB"];
  var index = 0;
  while (bytes >= 1024 && index < units.length - 1) {
    bytes /= 1024;
    index += 1;
  }
  var rounded = index === 0 ? Math.round(bytes) : Math.round(bytes * 10) / 10;
  return rounded + " " + units[index];
}

/** Truncation banner of a text payload, driven by the backend ``byte_limit``.

    The budget is never hardcoded here: the backend sends the number that really
    cut the file (256 KB for source text, 1 MB for tables, notebooks and
    structures, 2 MB for GeoJSON), and a truncated ``.geojson`` says so
    explicitly because the geometry - not the file - is what got cut. */
function renderPreviewTruncationBanner(payload) {
  if (!payload || !payload.truncated) {
    return "";
  }
  var message;
  var limit = formatBytes(payload.byte_limit);
  if (payload.geojson_truncated) {
    message = "GeoJSON exceeds the " + (limit ? limit + " " : "") +
      "map preview limit \u2014 showing raw truncated text. Download the original " +
      "file to inspect the full map.";
  } else {
    message = limit
      ? "Preview limited to the first " + limit + " of the file."
      : "Preview limited to the first part of the file.";
  }
  return '<div class="preview-banner">' + escapeHtml(message) + "</div>";
}

/** JSON / text: escaped monospace viewer. Markdown files and Jupyter notebooks
    (`format: "markdown"` from the backend) get the Rendered | Raw toggle. */
function renderPreviewCode(payload, entry) {
  var content = String(payload.content === null || payload.content === undefined
    ? ""
    : payload.content);
  var name = String(payload.inner_path || (entry && entry.key) || "");
  var banner = renderPreviewTruncationBanner(payload);

  var markdown = /\.md$/i.test(name) ||
    String(payload.format || "").toLowerCase() === "markdown";
  if (!markdown) {
    return banner + '<pre class="preview-code">' + escapeHtml(content) + "</pre>";
  }

  var raw = previewState.view === "md-raw";
  var toggle = '<div class="preview-tools">' +
    '<div class="preview-view-toggle" role="group" aria-label="Rendered or raw Markdown">' +
      '<button type="button" data-md-view="rendered" class="' +
        (raw ? "" : "is-active") + '">Rendered</button>' +
      '<button type="button" data-md-view="raw" class="' +
        (raw ? "is-active" : "") + '">Raw</button>' +
    "</div></div>";
  return banner + toggle + (raw
    ? '<pre class="preview-code">' + escapeHtml(content) + "</pre>"
    : '<div class="preview-markdown">' + renderMarkdown(content) + "</div>");
}

/** Inline Markdown on already escaped text: code, bold, links and http(s) URLs. */
function renderMarkdownInline(text) {
  return String(text)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(PREVIEW_MD_LINK_RE, function (match, label, href, bare) {
      return bare ? renderMarkdownBareUrl(bare) : renderMarkdownLink(label, href);
    });
}

/* One `[label](url)` token or one bare URL. The document is already escaped, so
   neither the label nor the target can carry markup of its own. */
var PREVIEW_MD_LINK_RE = /\[([^\[\]]*)\]\(([^()\s]*)\)|(https?:\/\/[^\s<]+)/g;

/** Bare `http(s)://` token: trailing punctuation stays outside the anchor. */
function renderMarkdownBareUrl(url) {
  var trailing = "";
  while (url.length && ".,;:!?)]".indexOf(url.charAt(url.length - 1)) !== -1) {
    trailing = url.charAt(url.length - 1) + trailing; /* punctuation stays outside */
    url = url.slice(0, -1);
  }
  return '<a href="' + url + '" target="_blank" rel="noopener noreferrer">' +
    url + "</a>" + trailing;
}

/** `[label](url)`: an http(s) target is validated through ``safeUrl()`` and opens
    in a new tab, a relative `#anchor` becomes inline code (the dashboard is a
    single page, so the link would navigate nowhere), and any other scheme keeps
    its label as plain text instead of becoming a clickable payload. */
function renderMarkdownLink(label, href) {
  var text = String(label === null || label === undefined ? "" : label).trim();
  var target = String(href === null || href === undefined ? "" : href).trim();
  if (target.charAt(0) === "#") {
    return "<code>" + (text || target) + "</code>";
  }
  var url = safeUrl(target);
  if (!url) {
    return text || target;
  }
  return '<a href="' + url + '" target="_blank" rel="noopener noreferrer">' +
    (text || url) + "</a>";
}

/* A pipe-table rule row: `| --- | :---: |` (outer pipes are optional). */
var PREVIEW_MD_TABLE_RULE_RE = /^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?$/;

/** Cells of one pipe-table row, without the optional outer pipes. */
function previewMarkdownCells(line) {
  var text = String(line).trim();
  if (text.charAt(0) === "|") {
    text = text.slice(1);
  }
  if (text.charAt(text.length - 1) === "|") {
    text = text.slice(0, -1);
  }
  var cells = text.split("|");
  for (var i = 0; i < cells.length; i += 1) {
    cells[i] = cells[i].trim();
  }
  return cells;
}

/** True when line ``index`` opens a pipe table, i.e. the next line is its rule. */
function previewMarkdownTableStart(lines, index) {
  var line = String(lines[index] || "").trim();
  if (!line || line.charAt(0) !== "|" || line.indexOf("|", 1) === -1) {
    return false;
  }
  return index + 1 < lines.length &&
    PREVIEW_MD_TABLE_RULE_RE.test(String(lines[index + 1] || "").trim());
}

/** One pipe table as a plain HTML table. Every cell is an already escaped token,
    so a cell can only ever carry the inline markup renderMarkdownInline() adds. */
function renderMarkdownTable(header, rows) {
  var head = "";
  for (var h = 0; h < header.length; h += 1) {
    head += "<th>" + renderMarkdownInline(header[h]) + "</th>";
  }
  var body = "";
  for (var r = 0; r < rows.length; r += 1) {
    var line = "";
    for (var c = 0; c < header.length; c += 1) {
      var cell = rows[r][c] === undefined || rows[r][c] === null ? "" : rows[r][c];
      line += "<td>" + renderMarkdownInline(cell) + "</td>";
    }
    body += "<tr>" + line + "</tr>";
  }
  return '<table class="preview-md-table"><thead><tr>' + head +
    "</tr></thead><tbody>" + body + "</tbody></table>";
}

/** Minimal Markdown (headings, bold, code, fences, lists, links, pipe tables),
    XSS-safe: the whole document is escaped before any markup is added. */
function renderMarkdown(text) {
  var source = escapeHtml(String(text === null || text === undefined ? "" : text))
    .replace(/\r\n?/g, "\n");

  var fences = [];
  /* A fence may name a language on its opening line ("```python"): the token is
     metadata, so only the code itself is kept for the <pre> block. */
  source = source.replace(/```([^\n`]*)\n([\s\S]*?)```/g, function (match, info, code) {
    fences.push('<pre class="preview-md-code">' +
      code.replace(/^\n+|\n+$/g, "") + "</pre>");
    return "\u0000" + (fences.length - 1) + "\u0000";
  });

  var html = [];
  var paragraph = [];
  var list = [];

  function flushParagraph() {
    if (paragraph.length) {
      html.push("<p>" + renderMarkdownInline(paragraph.join(" ")) + "</p>");
      paragraph = [];
    }
  }
  function flushList() {
    if (list.length) {
      html.push("<ul>" + list.join("") + "</ul>");
      list = [];
    }
  }
  function flushAll() {
    flushParagraph();
    flushList();
  }

  var lines = source.split("\n");
  for (var i = 0; i < lines.length; i += 1) {
    var trimmed = lines[i].trim();
    var fence = /^\u0000(\d+)\u0000$/.exec(trimmed);
    if (fence) {
      flushAll();
      html.push(fences[Number(fence[1])]);
      continue;
    }
    if (!trimmed) {
      flushAll();
      continue;
    }
    var heading = /^(#{1,3})\s+(.*)$/.exec(trimmed);
    if (heading) {
      flushAll();
      var level = heading[1].length + 2; /* h3-h5: never shadow the page h1/h2 */
      html.push("<h" + level + ">" + renderMarkdownInline(heading[2]) +
        "</h" + level + ">");
      continue;
    }
    if (previewMarkdownTableStart(lines, i)) {
      flushAll();
      var header = previewMarkdownCells(lines[i]);
      var tableRows = [];
      var row = i + 2;
      while (row < lines.length && String(lines[row]).trim().charAt(0) === "|") {
        tableRows.push(previewMarkdownCells(lines[row]));
        row += 1;
      }
      html.push(renderMarkdownTable(header, tableRows));
      i = row - 1;
      continue;
    }
    var bullet = /^[-*+]\s+(.*)$/.exec(trimmed);
    if (bullet) {
      flushParagraph();
      list.push("<li>" + renderMarkdownInline(bullet[1]) + "</li>");
      continue;
    }
    flushList();
    paragraph.push(trimmed);
  }
  flushAll();
  return html.join("");
}


/* -------------------------------------------------------------- PDF viewer */
/** Free the Blob URL of the PDF currently displayed. */
function releasePreviewPdf() {
  if (previewObjectUrl) {
    window.URL.revokeObjectURL(previewObjectUrl);
    previewObjectUrl = null;
  }
}

/** Decode a base64 payload (direct file or ZIP member) into raw bytes. */
function previewBase64Bytes(encoded) {
  var binary = window.atob(String(encoded));
  var bytes = new Uint8Array(binary.length);
  for (var i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

/** Base64 bytes as a Blob of ``mime``: the only inline PDF viewer that works
    when the repository answers the file URL with
    ``Content-Disposition: attachment`` (an <iframe src="https://..."> would
    start a download instead of rendering the document). */
function base64ToBlob(encoded, mime) {
  return new Blob([previewBase64Bytes(encoded)], { type: mime || "" });
}

/** PDF: every payload carries base64 bytes - a direct file is fetched by the
    backend under its 8 MB budget, a ZIP member is extracted in place - so both
    render through one Blob URL that the native viewer can paginate. */
function renderPreviewPdf(payload, entry) {
  /* Direct files carry content_base64, ZIP members keep pdf_base64. */
  var encoded = String(
    (payload && (payload.content_base64 || payload.pdf_base64)) || ""
  );
  if (!encoded) {
    return renderPreviewUnsupported(
      { reason: "The PDF bytes could not be decoded." },
      entry
    );
  }
  try {
    releasePreviewPdf();
    previewObjectUrl = window.URL.createObjectURL(
      base64ToBlob(encoded, "application/pdf")
    );
  } catch (error) {
    return renderPreviewUnsupported(
      { reason: "The PDF bytes could not be decoded." },
      entry
    );
  }
  var name = String(payload.inner_path || (entry && entry.key) || "PDF preview");
  var size = formatBytes(payload.byte_size);
  var note = payload.from_zip
    ? "PDF decoded from the ZIP archive in memory; only that member was read."
    : "PDF fetched in memory and rendered inline" +
      (size ? " (" + size + ")" : "") +
      " \u2014 the repository serves this file as a download, so the overlay " +
      "inlines the bytes instead of hot-linking it.";
  return '<iframe class="preview-pdf" src="' + escapeHtml(previewObjectUrl) +
    '" title="' + escapeHtml(name) + '"></iframe>' +
    '<p class="preview-status">' + escapeHtml(note) + "</p>";
}

/* --------------------------------------------------- image and unsupported */
/** Remote image URLs are hot-linked; ZIP-extracted ones are safe data URIs. */
function previewImageUrl(value) {
  var text = String(value === null || value === undefined ? "" : value).trim();
  if (/^data:image\/(?:png|jpeg|gif|webp|svg\+xml);base64,[A-Za-z0-9+/=]+$/.test(text)) {
    return text;
  }
  return safeUrl(text);
}

function renderPreviewImage(payload, entry) {
  var url = previewImageUrl(payload.image_url);
  if (!url) {
    return renderPreviewUnsupported(
      { reason: "The image URL could not be validated." },
      entry
    );
  }
  var name = String(payload.inner_path || (entry && entry.key) || "Image preview");
  var note = payload.from_zip
    ? "Image decoded from the ZIP archive in memory; only that member was read."
    : "Full-resolution image served directly by the repository.";
  return '<div class="preview-image-wrap"><img class="preview-image" src="' +
    escapeHtml(url) + '" alt="' + escapeHtml(name) + '" loading="lazy"></div>' +
    '<p class="preview-status">' + escapeHtml(note) + "</p>";
}

/** Compact badge bar of a TIFF header: the scientific raster metadata card. */
function renderPreviewTiffBadges(metadata) {
  var info = metadata || {};
  var bits = [];
  if (info.width && info.height) {
    bits.push(info.width + " x " + info.height + " px");
  }
  if (info.bit_depth) {
    bits.push(info.bit_depth + "-bit");
  }
  if (info.channels) {
    bits.push(info.channels === 1 ? "grayscale" : info.channels + " channels");
  }
  if (info.compression) {
    bits.push(info.compression);
  }
  if (info.photometric) {
    bits.push(info.photometric);
  }
  if (info.epsg) {
    bits.push("GeoTIFF, EPSG:" + info.epsg);
  } else if (info.geotiff) {
    bits.push("GeoTIFF");
  }
  if (info.tiled) {
    bits.push("tiled");
  }
  if (!bits.length) {
    return "";
  }
  var html = '<div class="preview-badges">';
  for (var i = 0; i < bits.length; i += 1) {
    html += '<span class="preview-badge">' + escapeHtml(bits[i]) + "</span>";
  }
  return html + "</div>";
}

/** Scientific raster: decoded PNG (backend) or the metadata card alone. */
function renderPreviewTiff(payload, entry) {
  var metadata = payload.metadata || {};
  var badges = renderPreviewTiffBadges(metadata);
  var note = String(payload.note || "");
  var url = payload.image_url ? previewImageUrl(payload.image_url) : "";
  if (!url) {
    var reason = String(payload.reason ||
      "This TIFF cannot be decoded in the browser.");
    return '<div class="preview-unsupported">' +
      "<p>" + escapeHtml(reason) + "</p>" + badges +
      (safeUrl(entry && entry.url)
        ? '<a class="preview-download" href="' +
          escapeHtml(safeUrl(entry.url)) +
          '" target="_blank" rel="noopener noreferrer">Download file</a>'
        : "") +
    "</div>";
  }
  var name = String(payload.inner_path || (entry && entry.key) || "TIFF preview");
  return badges +
    '<div class="preview-image-wrap"><img class="preview-image" src="' +
    escapeHtml(url) + '" alt="' + escapeHtml(name) + '" loading="lazy"></div>' +
    '<p class="preview-status">' + escapeHtml(
      (payload.inner_path
        ? "TIFF decoded from the archive in memory. "
        : "TIFF decoded by the backend and sent as PNG. ") + note
    ) + "</p>";
}

/** Video: hot-linked, so the browser streams it from the repository host. */
function renderPreviewVideo(payload, entry) {
  var url = safeUrl(payload.video_url || (entry && entry.url));
  if (!url) {
    return renderPreviewUnsupported(
      { reason: "The video URL could not be validated." },
      entry
    );
  }
  var mime = String(payload.mime || "video/mp4");
  return '<video class="preview-video" controls preload="metadata" src="' +
    escapeHtml(url) + '">Your browser cannot play this ' + escapeHtml(mime) +
    " file.</video>" +
    '<p class="preview-status">Playback streams directly from the repository ' +
    "host - nothing is downloaded through the harvester.</p>" +
    renderPreviewDownloadHint(entry);
}

function renderPreviewUnsupported(payload, entry) {
  var file = entry || {};
  var bits = [];
  if (payload && payload.inner_path) {
    bits.push(payload.inner_path);
  } else {
    if (file.key) {
      bits.push(file.key);
    }
    if (file.size_human) {
      bits.push(file.size_human);
    }
  }
  var reason = String(payload && payload.reason ? payload.reason :
    "This format cannot be previewed in the browser.");
  return '<div class="preview-unsupported">' +
    "<p>" + escapeHtml(reason) + "</p>" +
    (bits.length
      ? '<p class="preview-size">' + escapeHtml(bits.join(" \u00b7 ")) + "</p>"
      : "") +
    (safeUrl(file.url)
      ? '<a class="preview-download" href="' + escapeHtml(safeUrl(file.url)) +
        '" target="_blank" rel="noopener noreferrer">Download file</a>'
      : "") +
  "</div>";
}

/** Header notices of a GeoJSON payload: stream-recovered features, sampling,
    reprojected Swiss coordinates and a declared non-Swiss projected CRS. */
function renderPreviewGeojsonNotices(payload) {
  var notices = "";
  var shown = Number((payload && payload.features_shown) || 0);
  var total = Number((payload && payload.feature_count) || 0);
  if (payload && payload.truncated_preview) {
    var mapLimit = formatBytes(payload && payload.byte_limit);
    notices += '<div class="preview-banner">This file is larger than the ' +
      (mapLimit ? mapLimit + " " : "") + "map preview limit: the view shows the " +
      shown + " complete feature(s) recovered from the beginning of the file. " +
      "Download the original for the complete dataset.</div>";
  } else if (shown && total > shown) {
    notices += '<div class="preview-banner">This FeatureCollection holds ' + total +
      " features; the view renders the first " + shown +
      ". Download the original for the complete dataset.</div>";
  }
  var foreignCrs = String((payload && payload.unsupported_crs) || "");
  if (foreignCrs) {
    notices += '<div class="preview-banner">This dataset declares the projected CRS ' +
      escapeHtml(foreignCrs) + " - its coordinates are not WGS84, so a map " +
      "would place them wrongly. The overlay lists the features and their " +
      "properties instead; download the original to reproject them.</div>";
  }
  var codes = asArray(payload && payload.reprojected_from);
  if (codes.length) {
    notices += '<div class="preview-banner">Projected coordinates (' +
      escapeHtml(codes.join(", ")) +
      ") were transformed to WGS84 with built-in approximate formulas, so the " +
      "map shows their real location.</div>";
  }
  return notices;
}

/** Feature objects of any GeoJSON document: a bare geometry becomes one row. */
function previewGeojsonFeatures(payload) {
  var geojson = (payload && payload.geojson) || {};
  var type = String(geojson.type || "");
  if (type === "FeatureCollection") {
    return asArray(geojson.features);
  }
  if (type === "Feature") {
    return [geojson];
  }
  return type ? [{ type: "Feature", geometry: geojson, properties: {} }] : [];
}

/** Geometry-type badges of a feature list ("12 Point", "3 Polygon"). */
function renderPreviewGeojsonBadges(features) {
  var order = [];
  var counts = Object.create(null);
  for (var i = 0; i < features.length; i += 1) {
    var geometry = (features[i] && features[i].geometry) || {};
    var type = String(geometry.type || "Geometry");
    if (counts[type] === undefined) {
      counts[type] = 0;
      order.push(type);
    }
    counts[type] += 1;
  }
  if (!order.length) {
    return "";
  }
  var bits = [features.length + (features.length === 1 ? " feature" : " features")];
  for (var g = 0; g < order.length; g += 1) {
    bits.push(order[g] + " " + counts[order[g]]);
  }
  var html = '<div class="preview-badges">';
  for (var b = 0; b < bits.length; b += 1) {
    html += '<span class="preview-badge">' + escapeHtml(bits[b]) + "</span>";
  }
  return html + "</div>";
}

/** Property table of the first features: union of the property keys in the
    order they appear, with a leading "Geometry" column. */
function previewGeojsonPropertyTable(features) {
  var columns = ["Geometry"];
  var seen = Object.create(null);
  var kept = [];
  var limit = Math.min(features.length, PREVIEW_GEOJSON_PROPERTY_ROWS);
  for (var i = 0; i < limit; i += 1) {
    var feature = features[i] || {};
    var properties = feature.properties && typeof feature.properties === "object"
      ? feature.properties
      : {};
    var keys = Object.keys(properties);
    for (var k = 0; k < keys.length; k += 1) {
      if (!seen[keys[k]]) {
        seen[keys[k]] = true;
        columns.push(keys[k]);
      }
    }
    kept.push({ geometry: feature.geometry || {}, properties: properties });
  }
  var rows = [];
  for (var r = 0; r < kept.length; r += 1) {
    var row = [String(kept[r].geometry.type || "")];
    for (var c = 1; c < columns.length; c += 1) {
      var value = kept[r].properties[columns[c]];
      if (value !== null && typeof value === "object") {
        value = JSON.stringify(value);
      }
      row.push(value === null || value === undefined ? "" : value);
    }
    rows.push(row);
  }
  return { columns: kept.length ? columns : [], rows: rows };
}

/** A GeoJSON whose coordinates live in a foreign projected CRS is never mapped:
    the overlay shows what the document holds instead - feature and geometry
    badges plus the property table of its first 100 features. */
function renderPreviewGeojsonForeignShell(payload) {
  var features = previewGeojsonFeatures(payload);
  var table = previewGeojsonPropertyTable(features);
  var raw = previewState.view === "geojson-raw";
  var toggle = '<div class="preview-tools">' +
    '<div class="preview-view-toggle" role="group" ' +
      'aria-label="Feature properties or raw JSON">' +
      '<button type="button" data-geojson-view="properties" class="' +
        (raw ? "" : "is-active") + '">Properties</button>' +
      '<button type="button" data-geojson-view="raw" class="' +
        (raw ? "is-active" : "") + '">Raw JSON</button>' +
    "</div></div>";
  var body;
  if (raw || !table.columns.length) {
    body = '<pre class="preview-code">' + escapeHtml(prettyJson(payload.geojson)) + "</pre>";
  } else {
    body = renderPreviewTableBody(table.columns, table.rows);
    if (features.length > PREVIEW_GEOJSON_PROPERTY_ROWS) {
      body += '<p class="preview-status">Showing the properties of the first ' +
        PREVIEW_GEOJSON_PROPERTY_ROWS + " of " + features.length +
        " feature(s).</p>";
    }
  }
  return renderPreviewGeojsonBadges(features) + toggle + body;
}

/** GeoJSON: map container, status line and a formatted-JSON offline fallback,
    unless the document declares a CRS the map cannot place. */
function renderPreviewGeojsonShell(payload) {
  if (payload && payload.unsupported_crs) {
    return renderPreviewGeojsonNotices(payload) +
      renderPreviewGeojsonForeignShell(payload);
  }
  return renderPreviewGeojsonNotices(payload) +
    '<div class="preview-map" id="preview-map"></div>' +
    '<p class="preview-status" id="preview-map-status">Loading the interactive map\u2026</p>' +
    '<pre class="preview-code" id="preview-geojson-fallback" hidden>' +
      escapeHtml(prettyJson(payload.geojson)) +
    "</pre>";
}


/* ---------------------------------------------- 3D molecular structures */
/** Extension of a molecular structure payload, or "" for any other text. */
function previewStructureExtension(payload, entry) {
  var name = String((payload && payload.inner_path) || (entry && entry.key) || "");
  var ext = previewExtension(name);
  return PREVIEW_STRUCTURE_EXTENSIONS.indexOf(ext) === -1 ? "" : ext;
}

/** Element symbol of a free-form XYZ token: "CL", "C1", "fe2+" -> "Cl", "C", "Fe". */
function previewElementSymbol(token) {
  var letters = String(token === null || token === undefined ? "" : token)
    .replace(/^[^A-Za-z]+/, "")
    .replace(/[^A-Za-z].*$/, "");
  if (!letters) {
    return "";
  }
  return letters.charAt(0).toUpperCase() + letters.slice(1, 2).toLowerCase();
}

/** Element symbol from an atom *name*: PDB justifies two-letter elements to
    the left ("FE  ", "CA  " for calcium) and single-letter ones to the right
    (" CA " is the alpha carbon), while mmCIF labels use the case ("Fe1"). */
function previewElementFromAtomName(name) {
  var field = String(name === null || name === undefined ? "" : name);
  var letters = field.replace(/[^A-Za-z]/g, "");
  if (!letters) {
    return "";
  }
  var second = letters.charAt(1);
  if (!second) {
    return letters.charAt(0).toUpperCase();
  }
  var left = field.charAt(0) === letters.charAt(0) && field.charAt(2) === " ";
  var twoLetter = left || second === second.toLowerCase();
  return letters.charAt(0).toUpperCase() + (twoLetter ? second.toLowerCase() : "");
}

/** Atom lines of an XYZ file as 3Dmol reads them: one element symbol and three
    numbers, trailing site indices and suffixes dropped. */
function previewXyzAtoms(lines) {
  var atoms = [];
  for (var i = 2; i < lines.length; i += 1) {
    var tokens = lines[i].trim().split(/\s+/);
    if (tokens.length < 4) {
      continue;
    }
    var element = previewElementSymbol(tokens[0]);
    var x = Number(tokens[1]);
    var y = Number(tokens[2]);
    var z = Number(tokens[3]);
    if (!element || !isFinite(x) || !isFinite(y) || !isFinite(z)) {
      continue;
    }
    atoms.push(element + " " + x + " " + y + " " + z);
  }
  return atoms;
}

function previewPdbSymbols(lines) {
  var symbols = [];
  for (var i = 0; i < lines.length; i += 1) {
    var line = lines[i];
    if (!/^(ATOM|HETATM)\s/.test(line)) {
      continue;
    }
    var symbol = previewElementSymbol(line.slice(76, 78)) ||
      previewElementFromAtomName(line.slice(12, 16));
    if (symbol) {
      symbols.push(symbol);
    }
  }
  return symbols;
}

/** Element and label columns of the CIF ``_atom_site`` loop, or ``null``. */
function previewCifLoop(lines) {
  for (var i = 0; i < lines.length; i += 1) {
    if (lines[i].trim().toLowerCase() !== "loop_") {
      continue;
    }
    var fields = [];
    var row = i + 1;
    while (row < lines.length && lines[row].trim().charAt(0) === "_") {
      fields.push(lines[row].trim().split(/\s+/)[0].toLowerCase());
      row += 1;
    }
    var symbol = fields.indexOf("_atom_site_type_symbol");
    var label = fields.indexOf("_atom_site_label");
    if (fields.length && (symbol !== -1 || label !== -1)) {
      return { start: row, width: fields.length, symbol: symbol, label: label };
    }
  }
  return null;
}

function previewCifSymbols(lines) {
  var loop = previewCifLoop(lines);
  var symbols = [];
  if (!loop) {
    return symbols;
  }
  for (var i = loop.start; i < lines.length; i += 1) {
    var text = lines[i].trim();
    if (!text) {
      continue;
    }
    var head = text.charAt(0);
    if (head === "#" || head === "_" || text.toLowerCase() === "loop_" ||
        /^data_/i.test(text)) {
      break; /* end of the atom site loop */
    }
    var tokens = text.split(/\s+/);
    if (tokens.length < loop.width) {
      break; /* a row cut by the byte budget, or a record wrapped over lines */
    }
    var symbol = loop.symbol === -1 ? "" : previewElementSymbol(tokens[loop.symbol]);
    if (!symbol && loop.label !== -1) {
      symbol = previewElementFromAtomName(tokens[loop.label]);
    }
    if (symbol) {
      symbols.push(symbol);
    }
  }
  return symbols;
}

/** Parsed structure: the text handed to 3Dmol plus the element symbols of the
    atoms it holds.

    `.xyz` is normalised because 3Dmol refuses a file that announces more atoms
    than the buffer holds - exactly what a truncated `.xyz` looks like - and
    chokes on trailing site indices. `.pdb` and `.cif` are passed through
    untouched. In every format the last line of a *truncated* buffer is dropped,
    since the byte budget may have cut it in the middle of a record. The payload
    itself is never rewritten: the Raw view shows the file as it arrived. */
function previewStructureModel(content, ext, truncated) {
  var lines = String(content === null || content === undefined ? "" : content)
    .replace(/\r\n?/g, "\n").split("\n");
  if (truncated && lines.length > 1) {
    lines = lines.slice(0, -1);
  }
  if (ext === ".xyz") {
    var atoms = previewXyzAtoms(lines);
    var elements = [];
    for (var a = 0; a < atoms.length; a += 1) {
      elements.push(atoms[a].split(" ")[0]);
    }
    return {
      symbols: elements,
      text: atoms.length
        ? atoms.length + "\n" + (lines[1] || "") + "\n" + atoms.join("\n")
        : ""
    };
  }
  if (ext === ".pdb") {
    return { symbols: previewPdbSymbols(lines), text: lines.join("\n") };
  }
  return { symbols: previewCifSymbols(lines), text: lines.join("\n") };
}

/** Metadata badge bar of a 3D model: atom count, then the first elements. */
function renderPreviewStructureBadges(symbols) {
  var order = [];
  var counts = Object.create(null);
  for (var i = 0; i < symbols.length; i += 1) {
    var symbol = symbols[i];
    if (counts[symbol] === undefined) {
      counts[symbol] = 0;
      order.push(symbol);
    }
    counts[symbol] += 1;
  }
  if (!order.length) {
    return "";
  }
  var bits = [symbols.length + (symbols.length === 1 ? " atom" : " atoms")];
  var shown = Math.min(order.length, PREVIEW_STRUCTURE_MAX_ELEMENTS);
  for (var e = 0; e < shown; e += 1) {
    bits.push(order[e] + " " + counts[order[e]]);
  }
  if (order.length > shown) {
    bits.push("+" + (order.length - shown) + " more");
  }
  var html = '<div class="preview-badges">';
  for (var b = 0; b < bits.length; b += 1) {
    html += '<span class="preview-badge">' + escapeHtml(bits[b]) + "</span>";
  }
  return html + "</div>";
}

function previewStructureStyle() {
  for (var i = 0; i < PREVIEW_STRUCTURE_STYLES.length; i += 1) {
    if (PREVIEW_STRUCTURE_STYLES[i].value === previewState.structureStyle) {
      return previewState.structureStyle;
    }
  }
  return PREVIEW_STRUCTURE_STYLES[0].value;
}

/** Molecular structure: 3D model (default) or raw text, plus the element card.
    A file that carries no readable atom record falls back to the text alone. */
function renderPreviewStructure(payload, entry, ext, parsed) {
  var content = String(payload.content === null || payload.content === undefined
    ? ""
    : payload.content);
  var model = parsed || previewStructureModel(content, ext, !!payload.truncated);
  var banner = renderPreviewTruncationBanner(payload);
  if (!model.symbols.length) {
    return banner +
      '<div class="preview-banner">No atom record could be read from this file ' +
      "\u2014 showing the raw text instead.</div>" +
      '<pre class="preview-code">' + escapeHtml(content) + "</pre>";
  }
  if (payload.truncated) {
    banner += '<div class="preview-banner">The 3D model renders the atoms of ' +
      "this partial read only.</div>";
  }

  var raw = previewState.view === "structure-raw";
  var tools = '<div class="preview-tools">' +
    '<div class="preview-view-toggle" role="group" ' +
      'aria-label="3D model or raw structure">' +
      '<button type="button" data-structure-view="3d" class="' +
        (raw ? "" : "is-active") + '">3D</button>' +
      '<button type="button" data-structure-view="raw" class="' +
        (raw ? "is-active" : "") + '">Raw</button>' +
    "</div>";
  if (!raw) {
    var style = previewStructureStyle();
    tools += '<span class="preview-axis">' +
      '<label for="preview-structure-style">Style</label>' +
      '<select id="preview-structure-style" data-structure-style="style">';
    for (var s = 0; s < PREVIEW_STRUCTURE_STYLES.length; s += 1) {
      tools += '<option value="' + escapeHtml(PREVIEW_STRUCTURE_STYLES[s].value) + '"' +
        (PREVIEW_STRUCTURE_STYLES[s].value === style ? " selected" : "") + ">" +
        escapeHtml(PREVIEW_STRUCTURE_STYLES[s].label) + "</option>";
    }
    tools += "</select></span>";
  }
  tools += "</div>";

  var html = banner + renderPreviewStructureBadges(model.symbols) + tools;
  if (raw) {
    return html + '<pre class="preview-code">' + escapeHtml(content) + "</pre>";
  }
  return html +
    '<div class="preview-structure" id="preview-structure"></div>' +
    '<p class="preview-status" id="preview-structure-status">' +
      "Building the 3D model\u2026</p>" +
    '<pre class="preview-code" id="preview-structure-raw" hidden>' +
      escapeHtml(content) +
    "</pre>";
}

/** 3Dmol.js is injected from its CDN only the first time a structure is opened. */
function load3Dmol() {
  if (window.$3Dmol) {
    return Promise.resolve(window.$3Dmol);
  }
  if (structureLibraryPromise) {
    return structureLibraryPromise;
  }
  structureLibraryPromise = new Promise(function (resolve, reject) {
    var script = document.createElement("script");
    script.src = PREVIEW_3DMOL_URL;
    script.async = true;
    script.setAttribute("data-3dmol-js", "true");
    script.onload = function () {
      if (window.$3Dmol) {
        resolve(window.$3Dmol);
      } else {
        reject(new Error("3Dmol.js did not initialise"));
      }
    };
    script.onerror = function () {
      reject(new Error("3Dmol.js failed to load"));
    };
    document.head.appendChild(script);
  });
  structureLibraryPromise.catch(function () {
    structureLibraryPromise = null; /* allow a retry on the next structure */
  });
  return structureLibraryPromise;
}

/** 3Dmol style spec of the selected representation. */
function previewStructureStyleSpec(style) {
  if (style === "sphere") {
    return { sphere: { scale: 0.75, colorscheme: "Jmol" } };
  }
  if (style === "line") {
    return { line: { linewidth: 2, colorscheme: "Jmol" } };
  }
  return {
    stick: { radius: 0.14, colorscheme: "Jmol" },
    sphere: { scale: 0.28, colorscheme: "Jmol" }
  };
}

/** Re-style the live model after the style selector changed: no re-render. */
function applyPreviewStructureStyle() {
  var viewer = structureViewer;
  if (!viewer) {
    return;
  }
  try {
    viewer.setStyle({}, previewStructureStyleSpec(previewStructureStyle()));
    viewer.render();
  } catch (error) {
    /* the viewer was destroyed while the style changed */
  }
}

/** True when the browser hands out a WebGL context at all. 3Dmol 3.0.0 logs
    and swallows a failed context creation and then dereferences the null
    context (``clearDepth``), so the capability is probed first: a browser
    without WebGL gets an explanation instead of that TypeError. */
function previewWebglAvailable() {
  var kinds = ["webgl2", "webgl", "experimental-webgl"];
  for (var i = 0; i < kinds.length; i += 1) {
    var canvas = document.createElement("canvas");
    var context = null;
    try {
      context = canvas.getContext(kinds[i], { failIfMajorPerformanceCaveat: false });
    } catch (error) {
      context = null; /* an unknown context name can throw */
    }
    if (!context) {
      continue;
    }
    try {
      var lose = context.getExtension("WEBGL_lose_context");
      if (lose) {
        lose.loseContext(); /* the probe must not hold one of the few contexts */
      }
    } catch (error) {
      /* nothing to release */
    }
    return true;
  }
  return false;
}

/** 3Dmol sizes its canvas from the container, so the container must be attached
    and laid out first: a 0x0 box would build an invisible viewer. One frame is
    enough for a freshly rendered tab; after ten the mount stops waiting. */
function whenPreviewStructureReady(host, token, run, attempt) {
  var tries = attempt || 0;
  if (token !== previewState.token || !previewEls.body.contains(host)) {
    return; /* another file was selected in the meantime */
  }
  if ((host.clientWidth > 0 && host.clientHeight > 0) || tries >= 10) {
    run();
    return;
  }
  window.requestAnimationFrame(function () {
    whenPreviewStructureReady(host, token, run, tries + 1);
  });
}

function mountPreviewStructure(payload, ext, parsed) {
  var host = document.getElementById("preview-structure");
  var statusEl = document.getElementById("preview-structure-status");
  var fallbackEl = document.getElementById("preview-structure-raw");
  if (!host) {
    return;
  }
  var token = previewState.token;
  var model = parsed ||
    previewStructureModel(payload.content, ext, !!payload.truncated);

  /* Script load failure and a runtime/WebGL/parse failure are distinct: each
     logs the real error and states its own reason instead of blaming "offline". */
  function showFallback(message) {
    if (host) {
      host.hidden = true;
    }
    if (fallbackEl) {
      fallbackEl.hidden = false;
    }
    if (statusEl) {
      statusEl.hidden = false;
      statusEl.classList.add("is-warn");
      statusEl.textContent = message;
    }
  }

  function fail(stage, error) {
    var reason = (error && error.message) || String(error || "unknown error");
    console.warn("3Dmol preview " + stage + ": " + reason, error);
    showFallback("The 3D viewer " + stage + ": " + reason +
      ". Showing the raw structure instead.");
  }

  load3Dmol().then(function ($3Dmol) {
    if (token !== previewState.token || !previewEls.body.contains(host)) {
      return; /* another file was selected in the meantime */
    }
    if (!previewWebglAvailable()) {
      console.warn(
        "3Dmol preview could not start: WebGL is unavailable in this browser"
      );
      showFallback("This browser cannot start WebGL, which the 3D viewer " +
        "needs (hardware acceleration may be disabled, or the GPU/driver is " +
        "blocked). Showing the raw structure instead.");
      return;
    }
    whenPreviewStructureReady(host, token, function () {
      destroyPreviewStructure();
      try {
        var viewer = $3Dmol.createViewer(host, { backgroundColor: "#0f172a" });
        structureViewer = viewer;
        viewer.addModel(
          model.text,
          ext === ".xyz" ? "xyz" : ext === ".pdb" ? "pdb" : "cif"
        );
        applyPreviewStructureStyle();
        viewer.zoomTo();
        viewer.render();
      } catch (error) {
        fail("could not draw this structure", error);
        return;
      }
      if (statusEl) {
        statusEl.hidden = true;
      }
    });
  }, function (error) {
    fail("could not be loaded", error);
  });
}

/** Release the WebGL context before its container leaves the DOM. */
function destroyPreviewStructure() {
  var viewer = structureViewer;
  if (!viewer) {
    return;
  }
  structureViewer = null;
  var host = document.getElementById("preview-structure");
  var canvas = host ? host.querySelector("canvas") : null;
  try {
    if (typeof viewer.destroy === "function") {
      viewer.destroy(); /* drops the model, the canvas and its GL resources */
    } else {
      /* Older/newer viewers may lack destroy(): drop the model and the canvas. */
      if (typeof viewer.clear === "function") {
        viewer.clear();
      }
      if (host) {
        host.innerHTML = "";
      }
    }
  } catch (error) {
    console.warn("3Dmol viewer teardown failed", error);
  }
  releasePreviewWebgl(canvas);
}

/** Release one canvas' WebGL context: a browser hands out only a handful of
    live contexts, so opening structures in a row must not exhaust them. A
    canvas drawn through 3Dmol's shared offscreen context (bitmaprenderer)
    answers null here and keeps its context, which the next viewer reuses. */
function releasePreviewWebgl(canvas) {
  if (!canvas) {
    return;
  }
  try {
    var context = canvas.getContext("webgl2") || canvas.getContext("webgl");
    var lose = context && context.getExtension("WEBGL_lose_context");
    if (lose) {
      lose.loseContext();
    }
  } catch (error) {
    /* the context is already lost or not releasable */
  }
}

/* ------------------------------------------------------------ Leaflet map */
/** Leaflet is injected from unpkg only the first time a GeoJSON is opened. */
function loadLeaflet() {
  if (window.L) {
    return Promise.resolve(window.L);
  }
  if (leafletPromise) {
    return leafletPromise;
  }
  leafletPromise = new Promise(function (resolve, reject) {
    if (!document.querySelector("link[data-leaflet-css]")) {
      var css = document.createElement("link");
      css.rel = "stylesheet";
      css.href = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css";
      css.setAttribute("data-leaflet-css", "true");
      document.head.appendChild(css);
    }
    var script = document.createElement("script");
    script.src = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js";
    script.async = true;
    script.setAttribute("data-leaflet-js", "true");
    script.onload = function () {
      if (window.L) {
        resolve(window.L);
      } else {
        reject(new Error("Leaflet did not initialise"));
      }
    };
    script.onerror = function () {
      reject(new Error("Leaflet failed to load"));
    };
    document.head.appendChild(script);
  });
  leafletPromise.catch(function () {
    leafletPromise = null; /* allow a retry on the next GeoJSON preview */
  });
  return leafletPromise;
}

function mountPreviewMap(geojson) {
  var mapEl = document.getElementById("preview-map");
  var statusEl = document.getElementById("preview-map-status");
  var fallbackEl = document.getElementById("preview-geojson-fallback");
  if (!mapEl) {
    return;
  }
  loadLeaflet().then(function (L) {
    if (!previewEls.body.contains(mapEl)) {
      return; /* another file was selected in the meantime */
    }
    var map = L.map(mapEl, { scrollWheelZoom: true });
    previewState.map = map;
    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19,
      attribution: "&copy; OpenStreetMap contributors"
    }).addTo(map);
    var layer = L.geoJSON(geojson, { onEachFeature: bindPreviewFeaturePopup });
    layer.addTo(map);
    var bounds = layer.getBounds();
    if (bounds && bounds.isValid()) {
      map.fitBounds(bounds, { padding: [24, 24], maxZoom: 12 });
    } else {
      map.setView([46.52, 6.57], 3);
    }
    window.setTimeout(function () {
      map.invalidateSize();
    }, 120);
    if (statusEl) {
      statusEl.hidden = true;
    }
  }).catch(function () {
    if (mapEl) {
      mapEl.hidden = true;
    }
    if (fallbackEl) {
      fallbackEl.hidden = false;
    }
    if (statusEl) {
      statusEl.hidden = false;
      statusEl.classList.add("is-warn");
      statusEl.textContent =
        "The map library could not be loaded (offline?). Showing the formatted GeoJSON instead.";
    }
  });
}

function bindPreviewFeaturePopup(feature, layer) {
  var html = renderPreviewPopup(feature && feature.properties);
  if (html) {
    layer.bindPopup(html);
  }
}

function renderPreviewPopup(properties) {
  if (!properties || typeof properties !== "object") {
    return '<div class="preview-popup"><em>No properties</em></div>';
  }
  var keys = Object.keys(properties);
  if (!keys.length) {
    return '<div class="preview-popup"><em>No properties</em></div>';
  }
  var rows = "";
  var shown = Math.min(keys.length, 12);
  for (var i = 0; i < shown; i += 1) {
    var value = properties[keys[i]];
    if (value !== null && typeof value === "object") {
      value = prettyJson(value);
    }
    rows += "<dt>" + escapeHtml(keys[i]) + "</dt><dd>" +
      escapeHtml(value === null || value === undefined ? "" : value) + "</dd>";
  }
  if (keys.length > shown) {
    rows += "<dt>\u2026</dt><dd>" + (keys.length - shown) + " more field(s)</dd>";
  }
  return '<div class="preview-popup"><dl>' + rows + "</dl></div>";
}

function destroyPreviewMap() {
  if (previewState.map) {
    try {
      previewState.map.remove();
    } catch (error) {
      /* the container is already gone */
    }
    previewState.map = null;
  }
}


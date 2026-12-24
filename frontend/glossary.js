/* ==========================================================================
   UI glossary: the single source of truth for every tooltip of the dashboard.

   One entry per element a live user actually benefits from having explained -
   metrics, source buckets, non-obvious filters, badges and the 2D/3D viewer
   mechanics. Forty-odd entries, never more: the copy is one plain sentence of
   95 characters at most (150 for the few that must spell out live counts), and
   a control that explains itself on screen has no entry at all.

     label  what the control shows on screen
     tip    one short sentence (a function only where the text embeds a live
            constant, such as the 2D Canvas caps or the bucket arithmetic)

   `index.html` reads entries through `data-tip="section.key"`, which
   `applyUiGlossary()` copies onto `data-tooltip`; `app.js` and `preview.js`
   read or emit them through `uiTip("section.key")` / `uiTooltipAttr()`. No
   element ever gets a native `title` box, so two tooltips can never show at
   once. Loaded before `preview.js` and `app.js`; pure definitions at parse
   time.
   ========================================================================== */
"use strict";

var UI_GLOSSARY_SECTIONS = [
  { key: "metrics", label: "Header, status and counters" },
  { key: "filters", label: "Window, search and filters" },
  { key: "actions", label: "Actions and console" },
  { key: "badges", label: "Badges and indicators" },
  { key: "columns", label: "Card fields and table columns" },
  { key: "viewer", label: "Preview overlay and viewer controls" }
];

var UI_GLOSSARY = {
  /* ------------------------------------------------- header and counters */
  metrics: {
    dbScope: {
      label: "Database",
      tip: "Every saved record, regardless of the current filters."
    },
    dbStored: {
      label: "N stored",
      tip: "All saved records: Zenodo-only + Infoscience-only + merged."
    },
    dbZenodo: {
      label: "Database: Zenodo",
      tip: "Saved Zenodo-only records (excludes DOI-merged records)."
    },
    dbInfoscience: {
      label: "Database: Infoscience",
      tip: "Saved Infoscience-only records (excludes DOI-merged records)."
    },
    dbMerged: {
      label: "Database: Merged",
      tip: "One record merged across Infoscience and Zenodo by DOI."
    },
    dbUnknown: {
      label: "Database: Unknown",
      tip: "Saved records whose source names neither repository."
    },
    totalsNote: {
      label: "Totals incl. merged",
      tip: function (arithmetic) {
        return "Merged rows count in both sources: " +
          (arithmetic || "Zenodo = Zenodo-only + merged, " +
            "Infoscience = Infoscience-only + merged") + ".";
      }
    },
    snapshot: {
      label: "Snapshot time",
      tip: "When these results were last generated (UTC), not a data date."
    },
    viewScope: {
      label: "View",
      tip: "Rows the active filters and date window keep, by source."
    },
    viewZenodo: {
      label: "View: Zenodo",
      tip: "Zenodo-only rows in the current view (no Infoscience twin)."
    },
    viewInfoscience: {
      label: "View: Infoscience",
      tip: "Infoscience-only rows in the current view."
    },
    viewMerged: {
      label: "View: Merged",
      tip: "Rows merged across both repositories in the current view."
    },
    viewUnknown: {
      label: "View: Unknown",
      tip: "Rows in the current view with no repository tag."
    },
    metricLabs: {
      label: "Labs / Units",
      tip: "Distinct affiliations in view (not matched EPFL unit entries)."
    },
    metricNew: {
      label: "New (last run)",
      tip: "Added in the latest update (ignores current filters)."
    },
    metricUpdated: {
      label: "Updated (last run)",
      tip: "Changed in the latest update (ignores current filters)."
    }
  },


  /* ------------------------------------------------ window, search, units */
  filters: {
    presetAll: {
      label: "All Time",
      tip: "Checks all available history within per-page fetch limits."
    },
    dateFrom: {
      label: "From Date",
      tip: "Start date (uses added, created, or published date)."
    },
    dateTo: {
      label: "To Date",
      tip: "End date, inclusive (updates default to today)."
    },
    search: {
      label: "Search",
      tip: "Matches title, abstract, author, lab, PI, DOI, or keywords."
    },
    toggleEnac: {
      label: "ENAC Units Only",
      tip: "Keeps rows mapped to an ENAC unit or with ENAC parent units."
    },
    toggleCode: {
      label: "Has Code Repository",
      tip: "Keeps rows that link to a code repository (GitHub, GitLab...)."
    },
    toggleFunded: {
      label: "Grant Funded (ORD / Flagship)",
      tip: "Keeps records with any funding listed; ORD and flagship are just highlighted."
    },
    toggleSync: {
      label: "New / Updated Only",
      tip: "Keeps records added or changed in the latest update."
    },
    orgSummary: {
      label: "Organisation filters",
      tip: "All set filters must match one unit entry; others are External / Unmapped."
    },
    unmappedOption: {
      label: "External / Unmapped",
      tip: "No EPFL unit match; cannot combine with a unit filter."
    },
    noneOption: {
      label: "... not reported",
      tip: "Records whose matched EPFL unit lacks this field."
    }
  },

  /* ------------------------------------------- buttons, exports and links */
  actions: {
    runHarvest: {
      label: "Run Scraper (Live API)",
      tip: "Fetches live records (up to 25 Zenodo / 100 Infoscience per page)."
    },
    consoleLog: {
      label: "Scraper Live Console",
      tip: "Live activity log (keeps the latest 800 lines)."
    },
    copyId: {
      label: "Copy identifier",
      tip: "Copies the DOI or handle to the clipboard."
    }
  },

  /* ------------------------------------------------- badges and indicators */
  badges: {
    syncNew: {
      label: "NEW",
      tip: "Added during the latest update that saw this record."
    },
    syncUpdated: {
      label: "UPDATED",
      tip: "Details changed during the latest update that saw it."
    },
    unit: {
      label: "OrgUnit badge",
      tip: "Matched EPFL unit. Click to search this value."
    },
    grantOrd: {
      label: "ORD / flagship funding",
      tip: "Orange marks open research data, ORD, flagship or programme grants."
    },
    tiffGeo: {
      label: "GeoTIFF EPSG",
      tip: "Map projection code in the image; shown without reprojecting."
    }
  },

  /* -------------------------------------- card fields and table columns */
  columns: {
    date: {
      label: "Indexed",
      tip: "Date the repository added this record."
    },
    profileType: {
      label: "Profile: Type",
      tip: "Inferred from the previewed rows: numbers, dates, coordinates or text."
    },
    profileMissing: {
      label: "Profile: Missing",
      tip: "Share of previewed rows that are blank in this column."
    },
    profileSummary: {
      label: "Profile: Summary",
      tip: "Numeric: min, mean, max. Date: range. Text: distinct and top values."
    }
  },

  /* ------------------------------------- preview overlay and viewer tools */
  viewer: {
    chart: {
      label: "Chart",
      tip: "Plots the first 100 rows of the file."
    },
    chartLog: {
      label: "Log Y",
      tip: "Logarithmic Y scale; zero and negative values are skipped."
    },
    zipPreviewable: {
      label: "Previewable only",
      tip: "Only entries the preview can open."
    },
    zipPreviewablePartial: {
      label: "Previewable only (partial TAR)",
      tip: "Disabled: a partial TAR listing cannot open its entries."
    },
    threeD: {
      label: "3D WebGL",
      tip: "Interactive 3D view using your browser graphics (WebGL)."
    },
    threeDUnavailable: {
      label: "3D WebGL unavailable",
      tip: "No usable WebGL here. Click to retry once."
    },
    threeDFallbackNote: {
      label: "Per-file 3D fallback",
      tip: "This file could not be drawn in 3D: 2D Canvas for this file only."
    },
    canvas2d: {
      label: "2D Canvas",
      tip: function () {
        var caps = uiCanvasCaps();
        return "Built-in 2D view: up to " + caps.atoms +
          " atoms, " + caps.bonds + " inferred bonds, labels up to " +
          caps.labels + " atoms. Drag to rotate, wheel to zoom.";
      }
    },
    canvasLabelsOn: {
      label: "Labels",
      tip: function () {
        return "Draw element symbols on each atom (up to " +
          uiCanvasCaps().labels + " atoms, zoom in to read them).";
      }
    },
    canvasLabelsOff: {
      label: "Labels (disabled)",
      tip: function () {
        return "Off above " + uiCanvasCaps().labels +
          " atoms; hover an atom to inspect it.";
      }
    },
    canvasCapped: {
      label: "Capped",
      tip: "Appears when a display limit applies; hover for exact counts."
    }
  }
};

/* --------------------------------------------------------------- helpers */
/** The 2D Canvas caps preview.js declares, read at call time so the tooltips
 *  always match the code. The literals repeat those defaults and are used only
 *  when the glossary is read without preview.js (tests, or a load failure);
 *  tests/test_ui_glossary.py keeps the two in step. */
function uiCanvasCaps() {
  var caps = { atoms: 2500, bonds: 7500, labels: 1000 };
  if (typeof PREVIEW_CANVAS_MAX_ATOMS === "number") {
    caps.atoms = PREVIEW_CANVAS_MAX_ATOMS;
  }
  if (typeof PREVIEW_CANVAS_MAX_BONDS === "number") {
    caps.bonds = PREVIEW_CANVAS_MAX_BONDS;
  }
  if (typeof PREVIEW_CANVAS_LABEL_MAX_ATOMS === "number") {
    caps.labels = PREVIEW_CANVAS_LABEL_MAX_ATOMS;
  }
  return caps;
}

/** Glossary entry of "section.key", or null. */
function uiGlossaryEntry(key) {
  var parts = String(key === null || key === undefined ? "" : key).split(".");
  var node = UI_GLOSSARY;
  for (var i = 0; i < parts.length; i += 1) {
    if (!node || typeof node !== "object") {
      return null;
    }
    node = node[parts[i]];
  }
  return node && typeof node === "object" ? node : null;
}

/** Tooltip text of "section.key"; empty string for an unknown key. */
function uiTip(key, arg) {
  var entry = uiGlossaryEntry(key);
  if (!entry) {
    return "";
  }
  if (typeof entry.tip === "function") {
    return String(entry.tip(arg));
  }
  return String(entry.tip === null || entry.tip === undefined ? "" : entry.tip);
}

/** Visible label of "section.key"; the key itself when it has no entry. */
function uiLabel(key) {
  var entry = uiGlossaryEntry(key);
  return entry && entry.label ? String(entry.label) : String(key || "");
}

/** Every entry of one section, in declaration order: [{key, label, tip}]. */
function uiGlossaryEntries(sectionKey) {
  var group = UI_GLOSSARY[sectionKey] || {};
  var entries = [];
  for (var key in group) {
    if (!Object.prototype.hasOwnProperty.call(group, key)) {
      continue;
    }
    entries.push({
      key: sectionKey + "." + key,
      label: uiLabel(sectionKey + "." + key),
      tip: uiTip(sectionKey + "." + key)
    });
  }
  return entries;
}

/** `data-tooltip="..."` attribute for generated markup, or "" for no tip. */
function uiTooltipAttr(text) {
  var value = String(text === null || text === undefined ? "" : text);
  return value ? ' data-tooltip="' + escapeHtml(value) + '"' : "";
}

/** Copy every `data-tip` entry onto `data-tooltip`; never sets a native title. */
function applyUiGlossary(root) {
  var scope = root || (typeof document === "undefined" ? null : document);
  if (!scope || typeof scope.querySelectorAll !== "function") {
    return 0;
  }
  var nodes = scope.querySelectorAll("[data-tip]");
  var applied = 0;
  for (var i = 0; i < nodes.length; i += 1) {
    var node = nodes[i];
    var text = uiTip(node.getAttribute("data-tip"));
    if (typeof node.removeAttribute === "function") {
      node.removeAttribute("title"); /* one tooltip, never two */
    }
    if (text && typeof node.setAttribute === "function") {
      node.setAttribute("data-tooltip", text);
      applied += 1;
    }
  }
  return applied;
}



/* ------------------------------------------------------- tooltip popover */
/* One floating box for the whole dashboard. Every element carrying
   `data-tooltip` opens it (delegated: hover, keyboard focus, nothing per
   element), so no element needs a native `title` box and two tooltips can
   never show at once. Positioning is computed from the target rectangle:
   above it, flipped below when there is no room, clamped 8px inside the
   viewport, and above the preview modal (z-index 90 > 60). */
var UI_TOOLTIP_ID = "ui-tooltip";
var UI_TOOLTIP_DELAY = 180;      /* ms before a hover opens, 0 on focus */
var UI_TOOLTIP_MARGIN = 8;       /* px kept between the box and the viewport */
var UI_TOOLTIP_MAX_CHARS = 400;  /* a huge cell value never paints a wall */
var uiTooltipBound = false;
var uiTooltipTimer = null;
var uiTooltipPending = null;
var uiTooltipTarget = null;

/** The single box, created on first use; null outside a browser. */
function uiTooltipBox() {
  if (typeof document === "undefined" || !document.createElement) {
    return null;
  }
  var box = document.getElementById(UI_TOOLTIP_ID);
  if (!box) {
    box = document.createElement("div");
    box.id = UI_TOOLTIP_ID;
    box.className = "ui-tooltip";
    box.setAttribute("role", "tooltip");
    box.hidden = true;
    document.body.appendChild(box);
  }
  return box;
}

/** The element carrying `data-tooltip` at or above `node`, else null. */
function uiTooltipOwner(node) {
  var current = node;
  while (current && typeof current.getAttribute === "function") {
    if (current.getAttribute("data-tooltip")) {
      return current;
    }
    current = current.parentNode;
  }
  return null;
}

/** Close the box and cancel any hover delay still pending. */
function uiTooltipHide() {
  if (uiTooltipTimer !== null) {
    clearTimeout(uiTooltipTimer);
    uiTooltipTimer = null;
  }
  uiTooltipPending = null;
  uiTooltipTarget = null;
  if (typeof document === "undefined" || !document.getElementById) {
    return;
  }
  var box = document.getElementById(UI_TOOLTIP_ID);
  if (!box) {
    return;
  }
  box.classList.remove("is-visible");
  box.hidden = true;
}

/** Place the box above the target, else below it, clamped inside the viewport. */
function uiTooltipPlace(box, target) {
  var rect = target.getBoundingClientRect();
  var width = box.offsetWidth;
  var height = box.offsetHeight;
  var viewWidth = window.innerWidth ||
    (document.documentElement ? document.documentElement.clientWidth : 0);
  var viewHeight = window.innerHeight ||
    (document.documentElement ? document.documentElement.clientHeight : 0);
  var gap = 8;
  var top = rect.top - height - gap;
  var below = false;
  if (top < UI_TOOLTIP_MARGIN) {
    top = rect.bottom + gap;
    below = true;
  }
  if (top + height > viewHeight - UI_TOOLTIP_MARGIN) {
    top = viewHeight - height - UI_TOOLTIP_MARGIN;
  }
  if (top < UI_TOOLTIP_MARGIN) {
    top = UI_TOOLTIP_MARGIN;
  }
  var left = rect.left + (rect.width - width) / 2;
  if (left + width > viewWidth - UI_TOOLTIP_MARGIN) {
    left = viewWidth - width - UI_TOOLTIP_MARGIN;
  }
  if (left < UI_TOOLTIP_MARGIN) {
    left = UI_TOOLTIP_MARGIN;
  }
  box.style.top = Math.round(top) + "px";
  box.style.left = Math.round(left) + "px";
  box.setAttribute("data-placement", below ? "below" : "above");
}

/** Open the box for one element straight away (keyboard focus path). */
function uiTooltipShow(target) {
  if (!target || typeof target.getAttribute !== "function") {
    return;
  }
  var text = String(target.getAttribute("data-tooltip") || "").trim();
  if (!text) {
    return;
  }
  var box = uiTooltipBox();
  if (!box) {
    return;
  }
  if (text.length > UI_TOOLTIP_MAX_CHARS) {
    text = text.slice(0, UI_TOOLTIP_MAX_CHARS - 1).trim() + "\u2026";
  }
  uiTooltipPending = null;
  uiTooltipTarget = target;
  box.textContent = text;
  box.hidden = false;
  box.classList.remove("is-visible");
  uiTooltipPlace(box, target);
  /* Next frame, so the 120 ms fade runs instead of snapping into place. */
  var reveal = function () {
    if (uiTooltipTarget === target) {
      box.classList.add("is-visible");
    }
  };
  if (typeof window !== "undefined" && window.requestAnimationFrame) {
    window.requestAnimationFrame(reveal);
  } else {
    reveal();
  }
}

/** Wire the delegated listeners once; safe to call from every controller. */
function uiTooltipInit() {
  if (uiTooltipBound || typeof document === "undefined" ||
      typeof document.addEventListener !== "function") {
    return false;
  }
  uiTooltipBound = true;
  document.addEventListener("mouseover", function (event) {
    var target = uiTooltipOwner(event.target);
    if (!target || target === uiTooltipTarget || target === uiTooltipPending) {
      return;
    }
    uiTooltipHide();
    uiTooltipPending = target;
    uiTooltipTimer = setTimeout(function () {
      uiTooltipTimer = null;
      uiTooltipShow(target);
    }, UI_TOOLTIP_DELAY);
  });
  document.addEventListener("mouseout", function (event) {
    var target = uiTooltipOwner(event.target);
    if (!target) {
      return;
    }
    var next = event.relatedTarget;
    if (next && typeof target.contains === "function" && target.contains(next)) {
      return; /* still inside the target: a child-to-child move */
    }
    uiTooltipHide();
  });
  document.addEventListener("focusin", function (event) {
    var target = uiTooltipOwner(event.target);
    if (target) {
      uiTooltipHide();
      uiTooltipShow(target);
    }
  });
  document.addEventListener("focusout", uiTooltipHide);
  document.addEventListener("mousedown", uiTooltipHide, true);
  document.addEventListener("keydown", function (event) {
    if (event && event.key === "Escape") {
      uiTooltipHide();
    }
  });
  if (typeof window !== "undefined" && window.addEventListener) {
    window.addEventListener("scroll", uiTooltipHide, true);
    window.addEventListener("resize", uiTooltipHide);
  }
  return true;
}

/* ------------------------------------------------------ glossary panel */
/** Does one entry match the search box? Empty query keeps everything. */
function uiGlossaryMatches(entry, query) {
  var needle = String(query === null || query === undefined ? "" : query)
    .trim().toLowerCase();
  if (!needle) {
    return true;
  }
  var haystack = (String(entry && entry.label || "") + " " +
    String(entry && entry.tip || "")).toLowerCase();
  return haystack.indexOf(needle) !== -1;
}

/** Panel body for one search: empty sections are dropped, <dl> rows kept. */
function uiGlossaryPanelView(query) {
  var needle = String(query === null || query === undefined ? "" : query)
    .trim().toLowerCase();
  var html = "";
  var shown = 0;
  var total = 0;
  for (var s = 0; s < UI_GLOSSARY_SECTIONS.length; s += 1) {
    var section = UI_GLOSSARY_SECTIONS[s];
    var entries = uiGlossaryEntries(section.key);
    var kept = [];
    for (var i = 0; i < entries.length; i += 1) {
      total += 1;
      if (uiGlossaryMatches(entries[i], needle)) {
        kept.push(entries[i]);
      }
    }
    if (!kept.length) {
      continue;
    }
    shown += kept.length;
    html += '<section class="glossary-section" data-glossary-section="' +
      escapeHtml(section.key) + '">' +
      '<h3 class="glossary-section-title">' + escapeHtml(section.label) +
      '<span class="glossary-section-count">' + kept.length + "</span></h3><dl>";
    for (var k = 0; k < kept.length; k += 1) {
      html += '<div class="glossary-entry"><dt>' + escapeHtml(kept[k].label) +
        "</dt><dd>" + escapeHtml(kept[k].tip) + "</dd></div>";
    }
    html += "</dl></section>";
  }
  if (!shown) {
    html = '<p class="glossary-empty">No matching terms' +
      (needle ? " for \u201c" + escapeHtml(needle) + "\u201d" : "") + "</p>";
  }
  return { html: html, count: shown, total: total, query: needle };
}

/** Whole panel body for the empty query (initial render). */
function uiGlossaryPanelHtml() {
  return uiGlossaryPanelView("").html;
}


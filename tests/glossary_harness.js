/* Offline guard test for the dashboard's tooltip layer (frontend/glossary.js).
 *
 * Run by tests/test_ui_glossary.py (``node tests/glossary_harness.js``): no
 * browser, no network. It guards the contract the whole tooltip layer rests
 * on: ONE glossary file, loaded first, whose entries are few and short enough
 * to be read (a lean glossary, not an encyclopedia), whose every reference - a
 * `data-tip` attribute in index.html, a `uiTip("...")` call or a `tipKey` /
 * object mapping in app.js / preview.js - resolves (no dead key can outlive
 * its glossary entry), and which never falls back to a native `title`
 * tooltip. It also drives the popover against a stub DOM: hover delay, focus,
 * viewport clamping, flip below, dismiss on Escape, text truncation.
 */

"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const FRONTEND = path.join(__dirname, "..", "frontend");
const read = (name) => fs.readFileSync(path.join(FRONTEND, name), "utf8");
const GLOSSARY = read("glossary.js");
const PAGE = read("index.html");
const APP = read("app.js");
const PREVIEW = read("preview.js");

/* Ceilings. A tooltip is one glance: 95 characters is the ceiling for the
   prose, 150 for the few entries that must spell out live arithmetic or the
   2D Canvas caps, and the whole glossary stays a short list. */
const TIP_MAX = 95;
const TIP_MAX_LONG = 150;
const TIP_MIN = 30;
const LONG_TIP_KEYS = [
  "metrics.dbScope",
  "metrics.dbStored",
  "metrics.dbMerged",
  "metrics.viewMerged",
  "metrics.totalsNote",
  "viewer.canvas2d"
];
const ENTRY_MIN = 40;
const ENTRY_MAX = 75;

/* The glossary interpolates the 2D Canvas caps at call time; read the real
   numbers from preview.js so the tooltip text and the code are compared. */
function previewConstant(name) {
  const match = new RegExp("var " + name + " = (\\d+);").exec(PREVIEW);
  assert.ok(match, "preview.js declares " + name);
  return Number(match[1]);
}

function escapeHtml(value) {
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function createSandbox() {
  const sandbox = { console, escapeHtml };
  vm.createContext(sandbox);
  vm.runInContext(GLOSSARY, sandbox, { filename: "frontend/glossary.js" });
  sandbox.PREVIEW_CANVAS_MAX_ATOMS = previewConstant("PREVIEW_CANVAS_MAX_ATOMS");
  sandbox.PREVIEW_CANVAS_MAX_BONDS = previewConstant("PREVIEW_CANVAS_MAX_BONDS");
  sandbox.PREVIEW_CANVAS_LABEL_MAX_ATOMS =
    previewConstant("PREVIEW_CANVAS_LABEL_MAX_ATOMS");
  return sandbox;
}

function scriptOrder() {
  const glossary = PAGE.indexOf('<script src="glossary.js"></script>');
  const preview = PAGE.indexOf('<script src="preview.js"></script>');
  const app = PAGE.indexOf('<script src="app.js"></script>');
  assert.ok(glossary !== -1, "index.html loads the glossary");
  assert.ok(glossary < preview && preview < app,
    "the glossary loads before preview.js and app.js");
}

function everyEntryIsShort() {
  const sandbox = createSandbox();
  const sections = sandbox.UI_GLOSSARY_SECTIONS;
  assert.ok(Array.isArray(sections) && sections.length > 0, "sections exist");
  const sectionKeys = sections.map((section) => section.key);
  /* Compared as text: the values come from the vm realm, whose Array
     prototype is not the harness one. */
  assert.strictEqual(
    Object.keys(sandbox.UI_GLOSSARY).sort().join(","),
    sectionKeys.slice().sort().join(","),
    "every glossary group is listed in UI_GLOSSARY_SECTIONS"
  );
  let count = 0;
  for (const section of sections) {
    assert.ok(section.label && section.label.length <= 60,
      "section " + section.key + " has a short label");
    for (const entry of sandbox.uiGlossaryEntries(section.key)) {
      count += 1;
      const tip = entry.tip;
      const ceiling = LONG_TIP_KEYS.indexOf(entry.key) === -1
        ? TIP_MAX
        : TIP_MAX_LONG;
      assert.ok(entry.label && entry.label.trim().length > 0,
        entry.key + " has a visible label");
      assert.ok(typeof tip === "string" && tip.trim().length > 0,
        entry.key + " has a tooltip");
      assert.ok(tip.length >= TIP_MIN,
        entry.key + " still says something: " + tip.length + " characters");
      assert.ok(tip.length <= ceiling,
        entry.key + " is one glance, not a paragraph: " + tip.length +
        " characters (ceiling " + ceiling + ")");
      assert.ok(/^[\x20-\x7e]+$/.test(tip + entry.label),
        entry.key + " is ASCII English only");
      assert.ok(/[.!?)]$/.test(tip.trim()),
        entry.key + " ends as a full sentence: " + tip);
    }
  }
  assert.ok(count >= ENTRY_MIN && count <= ENTRY_MAX,
    "the glossary stays a short list: " + count + " entries");
}

/* One tooltip per element: a native `title` next to a `data-tooltip` would
   paint a second bubble and cannot be styled or dismissed. */
function noNativeTitles() {
  for (const source of [PAGE, APP]) {
    assert.ok(!/title="/.test(source),
      "no native title attribute next to the custom tooltip");
  }
  const titles = PREVIEW.match(/title="/g) || [];
  assert.strictEqual(titles.length, 1,
    "only the preview iframe keeps a title, for screen readers: " +
    titles.length);
  assert.ok(/'" title="' \+ escapeHtml\(name\) \+ '"><\/iframe>'/.test(PREVIEW),
    "that single title is the iframe label");
  for (const source of [GLOSSARY, PAGE, APP, PREVIEW]) {
    assert.ok(!/setAttribute\("title"/.test(source),
      "nothing sets a native title from script");
  }
}

function everyDataTipResolves() {
  const sandbox = createSandbox();
  const matches = PAGE.match(/data-tip="[^"]+"/g) || [];
  assert.ok(matches.length >= 12,
    "index.html marks its static controls: " + matches.length);
  for (const match of matches) {
    const key = match.slice('data-tip="'.length, -1);
    assert.ok(sandbox.uiTip(key).length > 0, "data-tip " + key + " resolves");
  }
}

function everyScriptCallResolves() {
  const sandbox = createSandbox();
  const pattern = /ui(?:Tip|Label|TooltipAttr)\(\s*"([a-z]+\.[A-Za-z0-9]+)"/g;
  let seen = 0;
  for (const source of [APP, PREVIEW]) {
    let match = pattern.exec(source);
    while (match) {
      seen += 1;
      assert.ok(sandbox.uiTip(match[1]).length > 0,
        "uiTip(" + match[1] + ") resolves");
      match = pattern.exec(source);
    }
    pattern.lastIndex = 0;
  }
  assert.ok(seen >= 20, "app.js and preview.js read the glossary: " + seen);
}

/* A retired glossary entry leaves dead references behind: a `tipKey` property, an
   object mapping such as `{ "Geometry": "columns.something" }` or a bare key
   literal would all render an empty tooltip in silence, because `uiTip()` answers
   "" for an unknown key. Every string whose section prefix is a real glossary
   section must therefore resolve - whatever shape it is written in. */
function everyDottedKeyResolves() {
  const sandbox = createSandbox();
  const sections = sandbox.UI_GLOSSARY_SECTIONS.map((section) => section.key);
  const patterns = [
    /tipKey:\s*"([a-z]+\.[A-Za-z0-9]+)"/g,
    /\{[^}\n]*"([a-z]+\.[A-Za-z0-9]+)"/g,
    /"([a-z]+\.[A-Za-z0-9]+)"/g
  ];
  let seen = 0;
  for (const [name, source] of [["app.js", APP], ["preview.js", PREVIEW]]) {
    for (const pattern of patterns) {
      let match = pattern.exec(source);
      while (match) {
        const key = match[1];
        if (sections.indexOf(key.split(".")[0]) !== -1) {
          seen += 1;
          assert.ok(sandbox.uiTip(key).length > 0,
            name + " still points at the retired glossary key " + key);
        }
        match = pattern.exec(source);
      }
      pattern.lastIndex = 0;
    }
  }
  assert.ok(seen >= 20, "the dead-key scan saw the key literals: " + seen);
}

function tooltipAttrIsEscaped() {
  const sandbox = createSandbox();
  assert.strictEqual(sandbox.uiTooltipAttr(""), "", "no text, no attribute");
  assert.strictEqual(sandbox.uiTooltipAttr(null), "", "null, no attribute");
  assert.strictEqual(
    sandbox.uiTooltipAttr('a "b" <c>'),
    ' data-tooltip="a &quot;b&quot; &lt;c&gt;"',
    "quotes and markup are escaped"
  );
}

function panelMirrorsTheGlossary() {
  const sandbox = createSandbox();
  const html = sandbox.uiGlossaryPanelHtml();
  for (const section of sandbox.UI_GLOSSARY_SECTIONS) {
    assert.ok(
      html.includes('<section class="glossary-section" data-glossary-section="' +
        section.key + '">'),
      "the panel lists the section " + section.key);
    assert.ok(
      html.includes('<h3 class="glossary-section-title">' + section.label),
      "the section header carries the label of " + section.key);
    for (const entry of sandbox.uiGlossaryEntries(section.key)) {
      assert.ok(html.includes("<dt>" + escapeHtml(entry.label) + "</dt>"),
        "the panel lists " + entry.key);
      assert.ok(html.includes("<dd>" + escapeHtml(entry.tip) + "</dd>"),
        "the panel prints the very same tooltip for " + entry.key);
    }
  }
  assert.ok(html.includes('<div class="glossary-entry">'),
    "every term is its own row");
  assert.ok(!html.includes('class="glossary-empty"'),
    "the unfiltered panel is never empty");
  assert.ok(html.indexOf("undefined") === -1, "no unresolved entry leaks out");
  /* The live count is the number of rows the panel actually prints. */
  const total = html.match(/glossary-entry/g).length;
  const view = sandbox.uiGlossaryPanelView("");
  assert.strictEqual(view.count, total, "the live count matches the rows");
  assert.strictEqual(view.total, total, "every entry is counted once");
}

function searchFiltersAndHidesEmptySections() {
  const sandbox = createSandbox();
  const all = sandbox.uiGlossaryPanelView("");
  const nothing = sandbox.uiGlossaryPanelView("zzzzz");
  assert.strictEqual(nothing.count, 0, "an unknown word matches nothing");
  assert.ok(nothing.html.includes("No matching terms"),
    "the panel says so instead of going blank");
  assert.ok(!nothing.html.includes("data-glossary-section"),
    "every empty section is dropped");

  const canvas = sandbox.uiGlossaryPanelView("  CANVAS  ");
  assert.ok(canvas.count > 0 && canvas.count < all.count,
    "a word narrows the list: " + canvas.count + " of " + all.count);
  assert.ok(canvas.html.includes('data-glossary-section="viewer"'),
    "the matching section is kept");
  assert.ok(!canvas.html.includes('data-glossary-section="actions"'),
    "a section with no match is dropped");
  assert.strictEqual(canvas.query, "canvas", "the query is trimmed, lowercased");

  /* The search covers the label as well as the prose. */
  const labels = sandbox.uiGlossaryPanelView("log y");
  assert.ok(labels.count >= 1 && labels.html.includes("Log Y"),
    "a label is searchable too");
  assert.ok(sandbox.uiGlossaryMatches({ label: "Log Y", tip: "x" }, "log"),
    "the matcher reads the label");
  assert.ok(sandbox.uiGlossaryMatches({ label: "x", tip: "Log Y" }, "log"),
    "the matcher reads the tip");
  assert.ok(!sandbox.uiGlossaryMatches({ label: "x", tip: "y" }, "log"),
    "and rejects a miss");
}

function applyCopiesIntoDataTooltip() {
  const sandbox = createSandbox();
  const nodes = [
    { key: "metrics.dbStored", tooltip: "", titles: [] },
    { key: "viewer.canvas2d", tooltip: "", titles: [] },
    { key: "metrics.doesNotExist", tooltip: "", titles: [] }
  ];
  const scope = {
    querySelectorAll(selector) {
      assert.strictEqual(selector, "[data-tip]");
      return nodes.map((node) => ({
        getAttribute: (name) => (name === "data-tip" ? node.key : null),
        setAttribute: (name, value) => {
          if (name === "data-tooltip") {
            node.tooltip = value;
          }
          if (name === "title") {
            node.titles.push(value);
          }
        }
      }));
    }
  };
  const applied = sandbox.applyUiGlossary(scope);
  assert.strictEqual(applied, 2, "only the resolvable keys get a tooltip");
  assert.strictEqual(nodes[0].tooltip, sandbox.uiTip("metrics.dbStored"));
  assert.ok(
    /2500 atoms/.test(nodes[1].tooltip) &&
      /7500 inferred bonds/.test(nodes[1].tooltip),
    "the 2D Canvas tooltip carries the live caps: " + nodes[1].tooltip
  );
  assert.strictEqual(nodes[2].tooltip, "", "an unknown key sets nothing");
  assert.deepStrictEqual(nodes[0].titles, [], "no native title is written");
  assert.strictEqual(sandbox.applyUiGlossary(null), 0,
    "no document, nothing to do");
}

/* ------------------------------------------------------- popover (stub DOM) */
function makeBox(tag) {
  const box = {
    tag: tag || "div",
    attrs: {},
    classes: [],
    hidden: true,
    textContent: "",
    style: {},
    offsetWidth: 140,
    offsetHeight: 32,
    setAttribute(name, value) { this.attrs[name] = String(value); },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attrs, name)
        ? this.attrs[name]
        : null;
    },
    appendChild() { return null; },
    contains() { return false; }
  };
  box.classList = {
    add(name) { if (box.classes.indexOf(name) === -1) { box.classes.push(name); } },
    remove(name) { box.classes = box.classes.filter((c) => c !== name); },
    contains(name) { return box.classes.indexOf(name) !== -1; }
  };
  return box;
}

function makeTarget(tip, rect, parent) {
  return {
    attrs: { "data-tooltip": tip },
    parentNode: parent || null,
    getAttribute(name) {
      return this.attrs[name] === undefined ? null : this.attrs[name];
    },
    getBoundingClientRect() { return rect; },
    contains() { return false; }
  };
}

function popoverSandbox() {
  const sandbox = createSandbox();
  const created = [];
  const listeners = {};
  const timers = [];
  sandbox.document = {
    documentElement: { clientWidth: 1000, clientHeight: 700 },
    body: { appendChild(element) { created.push(element); } },
    getElementById(id) {
      return id === "ui-tooltip" && created.length ? created[0] : null;
    },
    createElement(tag) { return makeBox(tag); },
    addEventListener(type, handler) {
      (listeners[type] = listeners[type] || []).push(handler);
    }
  };
  sandbox.window = {
    innerWidth: 1000,
    innerHeight: 700,
    addEventListener() {}
  };
  sandbox.setTimeout = (fn, ms) => {
    timers.push({ fn, ms });
    return timers.length;
  };
  sandbox.clearTimeout = () => {};
  return { sandbox, created, listeners, timers };
}

function popoverContract() {
  const env = popoverSandbox();
  const sandbox = env.sandbox;
  assert.strictEqual(sandbox.UI_TOOLTIP_ID, "ui-tooltip", "one box id");
  assert.strictEqual(sandbox.UI_TOOLTIP_DELAY, 180, "hover opens after a beat");
  assert.strictEqual(sandbox.UI_TOOLTIP_MARGIN, 8, "8px keeps it on screen");
  assert.strictEqual(sandbox.uiTooltipInit(), true, "the listeners wire up");
  assert.strictEqual(sandbox.uiTooltipInit(), false, "wiring twice is a no-op");
  for (const type of ["mouseover", "mouseout", "focusin", "focusout",
    "mousedown", "keydown"]) {
    assert.strictEqual((env.listeners[type] || []).length, 1,
      "one delegated " + type + " listener");
  }

  const box = sandbox.uiTooltipBox();
  assert.strictEqual(box.id, "ui-tooltip", "the box is created on demand");
  assert.strictEqual(box.getAttribute("role"), "tooltip",
    "and announced as such");
  assert.strictEqual(env.created.length, 1, "exactly one box, ever");

  /* A child of a marked element resolves to the marked element. */
  const parent = makeTarget(sandbox.uiTip("viewer.chart"), {
    top: 400, bottom: 420, left: 480, right: 520, width: 40, height: 20
  });
  const child = makeTarget("", {
    top: 400, bottom: 420, left: 480, right: 520, width: 40, height: 20
  }, parent);
  assert.strictEqual(sandbox.uiTooltipOwner(child), parent,
    "hovering a child opens the parent tooltip");
  assert.strictEqual(sandbox.uiTooltipOwner(makeTarget("", {})), null,
    "an unmarked element opens nothing");

  /* Show above the target, centred, and clamped inside the viewport. */
  sandbox.uiTooltipShow(parent);
  assert.strictEqual(box.hidden, false, "the box opens");
  assert.strictEqual(box.textContent, sandbox.uiTip("viewer.chart"));
  assert.ok(box.classList.contains("is-visible"), "and fades in");
  assert.strictEqual(box.getAttribute("data-placement"), "above");
  assert.strictEqual(box.style.top, "360px", "8px above the target");
  assert.ok(parseInt(box.style.left, 10) >= 8, "never off the left edge");

  /* No room above: flip below. No room right: clamp. */
  const topLeft = makeTarget("Tip", {
    top: 2, bottom: 22, left: 2, right: 22, width: 20, height: 20
  });
  sandbox.uiTooltipShow(topLeft);
  assert.strictEqual(box.getAttribute("data-placement"), "below",
    "it flips below when the top is out of room");
  assert.strictEqual(box.style.top, "30px", "8px under the target");
  assert.strictEqual(box.style.left, "8px", "clamped to the 8px margin");

  const farRight = makeTarget("Tip", {
    top: 400, bottom: 420, left: 980, right: 1000, width: 20, height: 20
  });
  sandbox.uiTooltipShow(farRight);
  assert.strictEqual(box.style.left, "852px", "1000 - 140 - 8: inside the edge");

  /* Dismiss paths. */
  sandbox.uiTooltipHide();
  assert.strictEqual(box.hidden, true, "hide closes the box");
  assert.ok(!box.classList.contains("is-visible"), "and drops the fade class");

  sandbox.uiTooltipShow(parent);
  for (const handler of env.listeners.keydown) {
    handler({ key: "Escape" });
  }
  assert.strictEqual(box.hidden, true, "Escape dismisses it");
  sandbox.uiTooltipShow(parent);
  for (const handler of env.listeners.mouseout) {
    handler({ target: parent, relatedTarget: null });
  }
  assert.strictEqual(box.hidden, true, "leaving the target dismisses it");

  /* Hover waits for the delay; focus does not. */
  const hovered = makeTarget(sandbox.uiTip("filters.search"), {
    top: 300, bottom: 320, left: 200, right: 260, width: 60, height: 20
  });
  env.timers.length = 0;
  for (const handler of env.listeners.mouseover) {
    handler({ target: hovered });
  }
  assert.strictEqual(env.timers.length, 1, "a hover arms one timer");
  assert.strictEqual(env.timers[0].ms, 180, "with the 180ms delay");
  assert.strictEqual(box.hidden, true, "nothing shows before the delay");
  env.timers[0].fn();
  assert.strictEqual(box.hidden, false, "and opens when it fires");
  assert.strictEqual(box.textContent, sandbox.uiTip("filters.search"));

  sandbox.uiTooltipHide();
  for (const handler of env.listeners.focusin) {
    handler({ target: hovered });
  }
  assert.strictEqual(box.hidden, false, "keyboard focus opens at once");

  /* An empty attribute opens nothing; a huge one is clipped. */
  sandbox.uiTooltipHide();
  sandbox.uiTooltipShow(makeTarget("   ", {
    top: 1, bottom: 2, left: 1, right: 2, width: 1, height: 1
  }));
  assert.strictEqual(box.hidden, true, "a blank tooltip never opens");
  const huge = "x".repeat(600);
  sandbox.uiTooltipShow(makeTarget(huge, {
    top: 300, bottom: 320, left: 200, right: 260, width: 60, height: 20
  }));
  assert.strictEqual(box.textContent.length, sandbox.UI_TOOLTIP_MAX_CHARS,
    "a huge value is clipped to the ceiling");
  assert.ok(/\u2026$/.test(box.textContent), "with an ellipsis, not mid-word");
}

/* The glossary falls back to its own literals when preview.js is not there to
   declare the 2D Canvas caps; those literals must be the very same numbers. */
function canvasCapsMatchPreview() {
  const bare = { console, escapeHtml };
  vm.createContext(bare);
  vm.runInContext(GLOSSARY, bare, { filename: "frontend/glossary.js" });
  const atoms = previewConstant("PREVIEW_CANVAS_MAX_ATOMS");
  const bonds = previewConstant("PREVIEW_CANVAS_MAX_BONDS");
  const labels = previewConstant("PREVIEW_CANVAS_LABEL_MAX_ATOMS");
  const canvas = bare.uiTip("viewer.canvas2d");
  assert.ok(canvas.indexOf(atoms + " atoms") !== -1,
    "2D Canvas names the atom cap: " + canvas);
  assert.ok(canvas.indexOf(bonds + " inferred bonds") !== -1,
    "2D Canvas names the bond cap: " + canvas);
  assert.ok(canvas.indexOf("labels up to " + labels + " atoms") !== -1,
    "2D Canvas names the label cap: " + canvas);
  assert.ok(bare.uiTip("viewer.canvasLabelsOn").indexOf(labels + " atoms") !== -1,
    "the Labels tooltip names the label cap");
  assert.ok(
    bare.uiTip("viewer.canvasLabelsOff").indexOf("Off above " + labels) === 0,
    "the disabled Labels tooltip names the label cap");
  assert.ok(bare.uiGlossaryPanelHtml().indexOf("undefined") === -1,
    "no cap is ever interpolated as undefined");
}

scriptOrder();
everyEntryIsShort();
noNativeTitles();
everyDataTipResolves();
everyScriptCallResolves();
everyDottedKeyResolves();
tooltipAttrIsEscaped();
canvasCapsMatchPreview();
panelMirrorsTheGlossary();
searchFiltersAndHidesEmptySections();
applyCopiesIntoDataTooltip();
popoverContract();
console.log("ui glossary guards: ok");


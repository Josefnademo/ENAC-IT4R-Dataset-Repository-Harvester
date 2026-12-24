/* Offline guard test for the molecular structure preview of frontend/preview.js.
 *
 * Run by tests/test_preview_and_api.py (``node tests/preview_structure_harness.js``):
 * no browser, no network and no GPU. The overlay script is evaluated in a ``vm``
 * context whose ``document``/``window`` stubs record what the mount asks for, so
 * the WebGL probe, the 3Dmol mount, the 2D Canvas fallback, the coordinate
 * parsers, the projection math and the teardown are asserted without a CDN.
 */

"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SOURCE = fs.readFileSync(
  path.join(__dirname, "..", "frontend", "preview.js"),
  "utf8"
);
/* index.html loads the tooltip glossary before preview.js: the overlay reads
   its strings through uiTip() at parse time, so the sandbox mirrors that. */
const GLOSSARY = fs.readFileSync(
  path.join(__dirname, "..", "frontend", "glossary.js"),
  "utf8"
);
const WATER = "2\nwater\nO 0 0 0\nH 0 0 1\n";
const PDB = [
  "ATOM      1  N   ALA A   1      11.104   6.134  -6.504  1.00  0.00           N  ",
  "HETATM    2  O   HOH A   2      -1.500   2.250   0.000  1.00  0.00           O  ",
  "ATOM      3  CA  ALA A   1     broken columns here",
  "TER",
  "ATOM      4  C   ALA A   1      12.000   6.000  -6.000  1.00  0.00           C  "
].join("\n");
const CIF_CARTN = [
  "data_water",
  "loop_",
  "_atom_site_label",
  "_atom_site_type_symbol",
  "_atom_site_Cartn_x",
  "_atom_site_Cartn_y",
  "_atom_site_Cartn_z",
  "O1 O 0.000 0.000 0.000",
  "H1 H 0.957 0.000 0.000",
  "bad C . . .",
  "H2 H -0.240 0.930 0.000",
  "#",
  "O9 O 9.000 9.000 9.000"
].join("\n");
const CIF_FRACT = [
  "data_cubic",
  "_cell_length_a 10.0(2)",
  "_cell_length_b 10.0",
  "_cell_length_c 10.0",
  "_cell_angle_alpha 90",
  "_cell_angle_beta 90",
  "_cell_angle_gamma 90",
  "loop_",
  "_atom_site_label",
  "_atom_site_fract_x",
  "_atom_site_fract_y",
  "_atom_site_fract_z",
  "Si1 0.5 0.0 0.0"
].join("\n");

/** VM-realm objects do not compare with ``deepStrictEqual``: copy them out. */
function plain(value) {
  return JSON.parse(JSON.stringify(value));
}

/** Recording 2D context: enough of the canvas API for the fallback renderer. */
function context2d() {
  const counts = Object.create(null);
  const bump = (name) => () => {
    counts[name] = (counts[name] || 0) + 1;
  };
  return {
    counts,
    count(name) { return counts[name] || 0; },
    setTransform: bump("setTransform"),
    clearRect: bump("clearRect"),
    fillRect: bump("fillRect"),
    beginPath: bump("beginPath"),
    arc: bump("arc"),
    fill: bump("fill"),
    stroke: bump("stroke"),
    moveTo: bump("moveTo"),
    lineTo: bump("lineTo"),
    fillText: bump("fillText")
  };
}

/** Descendant canvases of ``node``: the only selector the viewer teardown
 *  (discardPreviewViewer) needs, answered like the DOM instead of ``[]``. */
function canvasesIn(node, selector) {
  if (String(selector).toLowerCase() !== "canvas") {
    return [];
  }
  const found = [];
  const walk = (current) => {
    for (const child of current.children) {
      if (child.tagName === "CANVAS") {
        found.push(child);
      }
      walk(child);
    }
  };
  walk(node);
  return found;
}

/** Minimal DOM element: the mount reads ids, sizes, classes, children, events. */
function element(tag, id) {
  const node = {
    tagName: String(tag || "div").toUpperCase(),
    id: id || "",
    className: "",
    hidden: false,
    title: "",
    textContent: "",
    checked: false,
    width: 0,
    height: 0,
    style: {},
    children: [],
    attributes: {},
    listeners: [],
    clientWidth: 640,
    clientHeight: 460,
    canvas: null,
    classList: {
      names: new Set(),
      add(name) { this.names.add(name); },
      remove(name) { this.names.delete(name); },
      contains(name) { return this.names.has(name); },
      toggle(name, on) {
        if (on === undefined ? !this.names.has(name) : on) {
          this.names.add(name);
          return true;
        }
        this.names.delete(name);
        return false;
      }
    },
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    setAttribute(name, value) {
      this.attributes[name] = String(value);
      if (name === "title") {
        this.title = String(value); /* the DOM mirrors title as a property */
      }
    },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attributes, name)
        ? this.attributes[name]
        : null;
    },
    removeAttribute(name) {
      delete this.attributes[name];
      if (name === "title") {
        this.title = "";
      }
    },
    addEventListener(type, handler) {
      this.listeners.push({ type, handler });
    },
    removeEventListener(type, handler) {
      this.listeners = this.listeners.filter(
        (entry) => entry.type !== type || entry.handler !== handler
      );
    },
    querySelector(selector) {
      if (selector === "canvas") {
        return this.canvas ||
          this.children.find((child) => child.tagName === "CANVAS") || null;
      }
      return null;
    },
    getBoundingClientRect() {
      return { left: 0, top: 0, width: this.clientWidth, height: this.clientHeight };
    },
    contains() { return true; },
    querySelectorAll(selector) { return canvasesIn(this, selector); },
    /** Dispatch one recorded listener the way the browser would. */
    fire(type, extra) {
      const event = Object.assign({
        type,
        clientX: 0,
        clientY: 0,
        button: 0,
        shiftKey: false,
        deltaY: 0,
        preventDefault() {}
      }, extra || {});
      this.listeners
        .filter((entry) => entry.type === type)
        .forEach((entry) => entry.handler(event));
    }
  };
  Object.defineProperty(node, "innerHTML", {
    get: function () { return node._html || ""; },
    set: function (value) {
      node._html = String(value);
      node.children = [];
    }
  });
  return node;
}

/** Depth-first search of the fake DOM for a node matching ``test``. */
function findNode(node, test) {
  if (test(node)) {
    return node;
  }
  for (const child of node.children) {
    const found = findNode(child, test);
    if (found) {
      return found;
    }
  }
  return null;
}


/** One script page. ``settings``:
 *  - ``gl(kind)``: answer for every ``canvas.getContext(webgl*)`` probe,
 *  - ``library``: false leaves ``window.$3Dmol`` undefined (offline CDN),
 *  - ``onScript``: called with the injected ``<script>`` (fire onerror/onload),
 *  - ``context2d``: false refuses the 2D context (broken canvas fallback),
 *  - ``observer``: false removes ``ResizeObserver`` (window resize path). */
function createPage(settings) {
  const options = settings || {};
  const elements = {
    "preview-structure": element("div", "preview-structure"),
    "preview-structure-status": element("p", "preview-structure-status"),
    "preview-structure-raw": element("pre", "preview-structure-raw"),
    "preview-modal": element("div", "preview-modal"),
    "preview-body": element("div", "preview-body"),
    "preview-title": element("h2", "preview-title"),
    "preview-file-field": element("label", "preview-file-field"),
    "preview-file": element("select", "preview-file"),
    "preview-size": element("span", "preview-size"),
    "preview-download": element("a", "preview-download"),
    "preview-close": element("button", "preview-close")
  };
  const page = {
    elements,
    host: elements["preview-structure"],
    status: elements["preview-structure-status"],
    fallback: elements["preview-structure-raw"],
    body: element("div", "preview-body"),
    documentListeners: [],
    frames: [],
    cancelled: [],
    timers: [],
    warnings: [],
    created: [],
    scripts: [],
    observers: [],
    viewer: null,
    sandbox: null
  };
  const glFactory = typeof options.gl === "function"
    ? options.gl
    : (kind) => (kind === "2d" ? null : { getExtension: () => null });

  function makeCanvas() {
    const canvas = element("canvas");
    canvas.getContext = (kind) => {
      if (kind === "2d") {
        if (options.context2d === false) {
          return null;
        }
        canvas.context2d = context2d();
        return canvas.context2d;
      }
      return glFactory(kind);
    };
    return canvas;
  }

  const sandbox = {
    console: {
      warn(...args) {
        page.warnings.push(
          args.map((value) => (value && value.message) || String(value)).join(" ")
        );
      }
    },
    document: {
      getElementById: (id) => elements[id] || null,
      createElement: (tag) =>
        (String(tag).toLowerCase() === "canvas" ? makeCanvas() : element(tag)),
      addEventListener(type, handler) {
        page.documentListeners.push({ type, handler });
      },
      removeEventListener(type, handler) {
        page.documentListeners = page.documentListeners.filter(
          (entry) => entry.type !== type || entry.handler !== handler
        );
      },
      head: {
        appendChild(script) {
          page.scripts.push(script);
          if (typeof options.onScript === "function") {
            options.onScript(script);
          }
          return script;
        }
      }
    },
    window: {
      devicePixelRatio: options.dpr || 1,
      requestAnimationFrame(callback) {
        page.frames.push(callback);
        return page.frames.length;
      },
      cancelAnimationFrame(id) {
        page.cancelled.push(id);
      },
      setTimeout(callback, delay) {
        page.timers.push({ callback, delay });
        return page.timers.length;
      },
      clearTimeout(id) {
        page.cleared = (page.cleared || []).concat(id);
      }
    },
    escapeHtml(value) {
      return String(value === null || value === undefined ? "" : value)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    },
    asArray(value) {
      if (Array.isArray(value)) {
        return value;
      }
      return value === null || value === undefined ? [] : [value];
    }
  };
  if (options.observer !== false) {
    sandbox.ResizeObserver = function (callback) {
      this.callback = callback;
      this.targets = [];
      this.disconnected = false;
      page.observers.push(this);
    };
    sandbox.ResizeObserver.prototype.observe = function (target) {
      this.targets.push(target);
    };
    sandbox.ResizeObserver.prototype.disconnect = function () {
      this.disconnected = true;
    };
  }
  vm.createContext(sandbox);
  vm.runInContext(GLOSSARY, sandbox, { filename: "frontend/glossary.js" });
  vm.runInContext(SOURCE, sandbox, { filename: "frontend/preview.js" });
  page.sandbox = sandbox;
  sandbox.previewEls = { body: page.body };
  sandbox.previewState.token = 1;
  page.viewer = {
    models: [],
    destroyed: false,
    addModel(text, format) {
      this.models.push({ text, format });
    },
    setStyle() {},
    zoomTo() {},
    render() {},
    destroy() {
      this.destroyed = true;
    }
  };
  if (options.library !== false) {
    sandbox.window.$3Dmol = {
      createViewer(host, config) {
        page.created.push({ host, config });
        return page.viewer;
      }
    };
  }
  return page;
}

/** Let the resolved ``load3Dmol()`` promise and its ``.then`` callbacks run. */
const settle = () => new Promise((resolve) => setImmediate(resolve));

async function tick(times) {
  for (let i = 0; i < (times || 2); i += 1) {
    await settle();
  }
}

function drain(page) {
  while (page.frames.length) {
    page.frames.shift()();
  }
}

async function mount(page, content, ext) {
  page.sandbox.mountPreviewStructure({ content }, ext || ".xyz", null);
  await tick(2);
  drain(page);
}


/** XYZ, PDB and CIF coordinates: valid, empty and malformed input. */
async function coordinateParsers() {
  const page = createPage();
  const sandbox = page.sandbox;
  const model = (content, ext) =>
    sandbox.previewStructureModel(content, ext, false);

  const xyz = model(
    "4\nmixed\nO 0 0 0\nnot an atom\nH 0 0 1 charge\nNi1 1.5 -2 3 idx 1\n",
    ".xyz"
  );
  assert.deepStrictEqual(plain(xyz.atoms), [
    { symbol: "O", x: 0, y: 0, z: 0, index: 0 },
    { symbol: "H", x: 0, y: 0, z: 1, index: 1 },
    { symbol: "Ni", x: 1.5, y: -2, z: 3, index: 2 }
  ]);
  assert.deepStrictEqual(plain(xyz.symbols), ["O", "H", "Ni"]);
  assert.strictEqual(xyz.text.split("\n")[0], "3");
  assert.deepStrictEqual(plain(model("", ".xyz").atoms), [], "empty xyz");

  const pdb = model(PDB, ".pdb");
  assert.deepStrictEqual(plain(pdb.atoms), [
    { symbol: "N", x: 11.104, y: 6.134, z: -6.504, index: 0 },
    { symbol: "O", x: -1.5, y: 2.25, z: 0, index: 1 },
    { symbol: "C", x: 12, y: 6, z: -6, index: 2 }
  ], "the truncated ATOM row is skipped, 3 valid atoms remain");
  assert.deepStrictEqual(plain(model("", ".pdb").atoms), [], "empty pdb");

  const cif = model(CIF_CARTN, ".cif");
  assert.deepStrictEqual(plain(cif.atoms), [
    { symbol: "O", x: 0, y: 0, z: 0, index: 0 },
    { symbol: "H", x: 0.957, y: 0, z: 0, index: 1 },
    { symbol: "H", x: -0.24, y: 0.93, z: 0, index: 2 }
  ], "a CIF row of missing values is skipped, the loop ends at #");
  assert.deepStrictEqual(plain(model(CIF_FRACT, ".cif").atoms), [
    { symbol: "Si", x: 5, y: 0, z: 0, index: 0 }
  ], "fractional coordinates are converted through the unit cell");
  assert.deepStrictEqual(
    plain(model("data_x\nloop_\n_atom_site_label\n_atom_site_fract_x\n", ".cif").atoms),
    [],
    "fractional coordinates without a cell are not guessed"
  );
  assert.deepStrictEqual(plain(model("data_x\n_cell_length_a 5\n", ".cif").atoms), []);
}

/* 2500-atom structures for the bond-inference benchmark. They are built inside
   the sandbox (see benchBonds) so the timing measures the algorithm, not the
   cross-realm property access a vm harness pays on host-built objects. */
const GRID_2500 = "var atoms=[];for(var i=0;i<2500;i+=1){atoms.push(" +
  "{symbol:'C',x:(i%50)*1.4,y:Math.floor(i/50)*1.4,z:0,index:i});}";
const SPACED_2500 = "var atoms=[];for(var i=0;i<2500;i+=1){atoms.push(" +
  "{symbol:'C',x:i*10,y:0,z:0,index:i});}";
const LATTICE_2500 = "var atoms=[];for(var i=0;i<2500;i+=1){atoms.push(" +
  "{symbol:'C',x:(i%14)*1.2,y:(Math.floor(i/14)%14)*1.2," +
  "z:Math.floor(i/196)*1.2,index:i});}";

/** Run one bond sweep inside the sandbox; ``setup`` declares ``atoms``. */
function benchBonds(sandbox, setup) {
  return vm.runInContext(
    "(function(){" + setup + "var started=Date.now();" +
      "var bonds=previewStructureBonds(atoms);" +
      "return { ms: Date.now() - started, count: bonds.length };})()",
    sandbox
  );
}

/** Bond inference: water, coincident sites, and the large-structure cap. */
async function bondInference() {
  const page = createPage();
  const sandbox = page.sandbox;
  const water = sandbox.previewStructureBonds(
    sandbox.previewStructureModel("3\nwater\nO 0 0 0\nH 0.96 0 0\nH -0.24 0.93 0\n",
      ".xyz", false).atoms
  );
  assert.strictEqual(water.length, 2, "water keeps its two O-H bonds");
  assert.deepStrictEqual(
    plain(water).map((bond) => [bond.a, bond.b]),
    [[0, 1], [0, 2]]
  );

  const coincident = sandbox.previewStructureBonds([
    { symbol: "C", x: 0, y: 0, z: 0, index: 0 },
    { symbol: "C", x: 0.05, y: 0, z: 0, index: 1 }
  ]);
  assert.strictEqual(coincident.length, 0, "overlapping sites are not bonded");

  /* The caps allow a real protein-sized record, not just a small molecule. */
  assert.strictEqual(sandbox.PREVIEW_CANVAS_MAX_ATOMS, 2500);
  assert.strictEqual(sandbox.PREVIEW_CANVAS_MAX_BONDS, 7500);
  assert.strictEqual(sandbox.PREVIEW_CANVAS_LABEL_MAX_ATOMS, 1000);

  /* 2500 atoms spaced 10 A apart, followed by a bonded pair past the cap. */
  const pastCap = benchBonds(sandbox, SPACED_2500 +
    "atoms.push({symbol:'O',x:-105,y:0,z:0,index:2500});" +
    "atoms.push({symbol:'H',x:-104,y:0,z:0,index:2501});");
  assert.strictEqual(pastCap.count, 0,
    "atoms past PREVIEW_CANVAS_MAX_ATOMS are not bonded");

  /* A 50x50 grid (every pair swept, ~4900 bonds) and a 2500-atom sparse array
     (all 3.1 M pairs swept, no bond) must stay far below the freeze threshold. */
  const dense = benchBonds(sandbox, GRID_2500);
  assert.ok(dense.count > 4000,
    "the dense 2500-atom grid bonds: " + dense.count);
  assert.ok(dense.count <= sandbox.PREVIEW_CANVAS_MAX_BONDS,
    "the bond count is capped: " + dense.count);
  assert.ok(dense.ms < 2000,
    "dense 2500-atom inference stays responsive: " + dense.ms + " ms");

  const sparse = benchBonds(sandbox, SPACED_2500);
  assert.strictEqual(sparse.count, 0, "far-apart atoms never bond");
  assert.ok(sparse.ms < 2000,
    "sparse 2500-atom inference stays responsive: " + sparse.ms + " ms");

  /* A compact 3D lattice saturates PREVIEW_CANVAS_MAX_BONDS and stops there. */
  const capped = benchBonds(sandbox, LATTICE_2500);
  assert.strictEqual(capped.count, sandbox.PREVIEW_CANVAS_MAX_BONDS,
    "the 3D lattice stops exactly at the bond cap: " + capped.count);
  assert.ok(capped.ms < 2000, "capped inference stays responsive: " +
    capped.ms + " ms");

  console.log("     bond inference at 2500 atoms: dense " + dense.ms +
    " ms (" + dense.count + " bonds), sparse " + sparse.ms + " ms, " +
    "7500-bond cap " + capped.ms + " ms");
  assert.ok(dense.ms + sparse.ms + capped.ms < 4000,
    "total inference budget: " + (dense.ms + sparse.ms + capped.ms) + " ms");
}

/** Rotation and projection math of the 2D Canvas viewer. */
async function projectionMath() {
  const page = createPage();
  const sandbox = page.sandbox;
  const identity = plain(sandbox.previewRotationMatrix(0, 0));
  assert.deepStrictEqual(identity, [1, 0, 0, 0, 1, 0, 0, 0, 1]);

  const quarter = sandbox.previewRotationMatrix(Math.PI / 2, 0);
  const turned = sandbox.previewApplyMatrix(quarter, 1, 0, 0);
  assert.ok(Math.abs(turned.x) < 1e-9 && Math.abs(turned.z + 1) < 1e-9,
    "a 90 degree yaw turns +X into -Z");

  const view = {
    matrix: sandbox.previewRotationMatrix(0, 0),
    scale: 10,
    camera: 50,
    cx: 100,
    cy: 100,
    panX: 0,
    panY: 0,
    center: { x: 0, y: 0, z: 0 }
  };
  const near = sandbox.previewProjectAtom({ x: 1, y: 2, z: 10 }, view);
  assert.strictEqual(near.x, 112.5, "z = +10 is 1.25x nearer the camera");
  assert.strictEqual(near.y, 75, "screen Y grows downwards");
  assert.ok(near.z === 10, "depth keeps the rotated z");
  const panned = sandbox.previewProjectAtom(
    { x: 1, y: 2, z: 0 }, Object.assign({}, view, { panX: 5, panY: -5 })
  );
  assert.strictEqual(panned.x, 115);
  assert.strictEqual(panned.y, 75);

  const sorted = sandbox.previewProjectStructure([
    { symbol: "C", x: 0, y: 0, z: 5, index: 0 },
    { symbol: "O", x: 0, y: 0, z: -5, index: 1 }
  ], view, 0.28);
  assert.deepStrictEqual(
    plain(sorted).map((entry) => entry.atom.symbol),
    ["O", "C"],
    "farthest atom is drawn first"
  );
  assert.ok(sorted[1].radius > sorted[0].radius, "nearer spheres project larger");
}

/** The 3Dmol.js release pin must survive every change to the loader. */
async function pinnedLibrary() {
  assert.ok(
    /var PREVIEW_3DMOL_URL = "https:\/\/cdn\.jsdelivr\.net\/npm\/3dmol@3\.0\.0\/build\/3Dmol-min\.js";/
      .test(SOURCE),
    "PREVIEW_3DMOL_URL stays pinned to 3dmol@3.0.0"
  );
}


/** The WebGL probe: releases what it opens, rejects a lost context, caches. */
async function webglProbe() {
  let probes = 0;
  let released = 0;
  let extension = "";
  const page = createPage({
    gl: () => {
      probes += 1;
      return {
        isContextLost: () => false,
        getExtension: (name) => {
          extension = name;
          return { loseContext() { released += 1; } };
        }
      };
    }
  });
  const sandbox = page.sandbox;
  assert.strictEqual(sandbox.previewWebglAvailable(), true,
    "a webgl2 context is enough");
  assert.strictEqual(extension, "WEBGL_lose_context",
    "the probe asks for the real extension");
  assert.strictEqual(released, 1,
    "the probe releases the context it just created");

  const lostPage = createPage({
    gl: () => ({ isContextLost: () => true, getExtension: () => null })
  });
  assert.strictEqual(lostPage.sandbox.previewWebglAvailable(), false,
    "an already-lost context is not usable WebGL");

  const throwPage = createPage({
    gl: () => { throw new Error("no GPU process"); }
  });
  assert.strictEqual(throwPage.sandbox.previewWebglAvailable(), false,
    "a browser that throws while probing has no WebGL");

  assert.strictEqual(sandbox.previewStructureWebglSupport(), true);
  const before = probes;
  assert.strictEqual(sandbox.previewStructureWebglSupport(), true);
  assert.strictEqual(sandbox.previewStructureWebglSupport(), true);
  assert.strictEqual(probes, before, "the probe answer is cached");
  sandbox.previewStructureWebglSupport(true);
  assert.ok(probes > before, "an explicit refresh probes again");
}

/** A browser that refuses every WebGL context: the 3Dmol 3.0.0 crash case. */
async function webglUnavailable() {
  const page = createPage({ gl: () => null });
  await mount(page, WATER, ".xyz");
  assert.strictEqual(page.created.length, 0, "3Dmol is never created without WebGL");
  assert.strictEqual(page.host.hidden, false, "the 2D Canvas host stays visible");
  assert.strictEqual(page.fallback.hidden, true, "the raw text stays hidden");
  const canvas = page.host.querySelector("canvas");
  assert.ok(canvas, "the 2D Canvas fallback was mounted");
  assert.ok(canvas.context2d.count("arc") > 0, "the fallback painted atoms");
  assert.strictEqual(
    page.status.textContent,
    "Switched to 2D Canvas fallback (WebGL unavailable or lost)"
  );
  assert.ok(/WebGL/.test(page.warnings[0] || ""), "the refusal is logged");
  assert.ok(!/TypeError|clearDepth/.test(page.status.textContent),
    "no 3Dmol crash leaks into the status line");
  assert.ok(page.sandbox.structureCanvasView, "the canvas view is tracked");
  assert.strictEqual(page.sandbox.previewState.structureMode, "2d",
    "the mode stays on Canvas for the next structure");
}

/** Container laid out after the tab is painted, then torn down on file switch. */
async function deferredUntilVisible() {
  const lost = [];
  const viewerCanvas = {
    getContext: (kind) => (kind === "webgl2"
      ? { getExtension: (name) => (name === "WEBGL_lose_context"
        ? { loseContext: () => lost.push("viewer") }
        : null) }
      : null)
  };
  const page = createPage();
  page.host.canvas = viewerCanvas;
  page.host.clientWidth = 0;
  page.host.clientHeight = 0;
  page.sandbox.mountPreviewStructure({ content: WATER }, ".xyz", null);
  await tick(2);
  assert.strictEqual(page.created.length, 0, "a 0x0 container waits for layout");
  assert.ok(page.frames.length > 0, "the mount defers through requestAnimationFrame");
  page.host.clientWidth = 640;
  page.host.clientHeight = 460;
  drain(page);
  assert.strictEqual(page.created.length, 1, "the viewer is created once the container has a size");
  assert.strictEqual(page.created[0].host, page.host);
  assert.strictEqual(page.viewer.models[0].format, "xyz");
  assert.strictEqual(page.viewer.models[0].text.split("\n")[0], "2");
  assert.strictEqual(page.status.hidden, true, "the status line hides once the model is drawn");
  page.sandbox.destroyPreviewStructure();
  assert.strictEqual(page.viewer.destroyed, true, "destroy() runs on teardown");
  assert.strictEqual(page.sandbox.structureViewer, null, "no viewer survives a teardown");
  assert.deepStrictEqual(lost, ["viewer"], "the canvas WebGL context is released");
}

/** ``Ni1`` / ``Ni2`` site labels reach 3Dmol as plain element symbols. */
async function numberedLabels() {
  const page = createPage();
  const content = "2\nsandwich\nNi1 0 0 0\nNi2 1 0 0\n";
  await mount(page, content, ".xyz");
  assert.strictEqual(
    page.viewer.models[0].text,
    "2\nsandwich\nNi 0 0 0\nNi 1 0 0"
  );
  /* Array.from(): the parsed arrays come from the vm realm, not this one. */
  assert.deepStrictEqual(
    Array.from(page.sandbox.previewStructureModel(content, ".xyz", false).symbols),
    ["Ni", "Ni"]
  );
}

/** A 3Dmol viewer that throws mid-build drops to Canvas for that file only: the
    half-built viewer is torn down, its WebGL context released, and the global
    renderer choice stays untouched so the next valid file still opens in 3D. */
async function creationFailure() {
  const page = createPage();
  const lost = [];
  const viewer = {
    addModel() {
      /* What 3Dmol-min.js@3.0.0 throws inside GLModel.parseMolData. */
      throw new TypeError(
        "Cannot read properties of undefined (reading 'length')"
      );
    },
    setStyle() {},
    zoomTo() {},
    render() {},
    destroy() {
      this.destroyed = true;
    }
  };
  page.sandbox.window.$3Dmol = {
    createViewer(host) {
      page.created.push({ host });
      /* 3Dmol has its canvas and GL context before it parses the file. */
      const canvas = page.sandbox.document.createElement("canvas");
      canvas.getContext = (kind) => ({
        getExtension: (name) =>
          (name === "WEBGL_lose_context"
            ? { loseContext: () => lost.push(kind) }
            : null)
      });
      host.appendChild(canvas);
      page.viewerCanvas = canvas;
      return viewer;
    }
  };
  const pills = [element("button"), element("button")];
  pills[0].setAttribute("data-structure-mode", "3d");
  pills[1].setAttribute("data-structure-mode", "2d");
  page.sandbox.previewEls.body.querySelectorAll = (selector) =>
    (selector === "[data-structure-mode]" ? pills : []);
  await mount(page, WATER, ".xyz");

  assert.strictEqual(
    page.status.textContent,
    "Switched to 2D Canvas fallback (3Dmol.js could not render this file)",
    "a per-file 3Dmol failure is not reported as a missing library"
  );
  assert.ok(/3Dmol preview could not render this file/.test(page.warnings[0] || ""),
    "the failing stage is logged: " + page.warnings[0]);
  assert.ok(/reading 'length'/.test(page.warnings[0] || ""),
    "the real error is logged");
  assert.strictEqual(viewer.destroyed, true,
    "the half-built viewer is destroyed instead of leaking its GL buffers");
  assert.deepStrictEqual(lost, ["webgl2"],
    "the failed viewer's WebGL context is released");
  assert.strictEqual(page.sandbox.structureViewer, null, "no dangling viewer");
  assert.strictEqual(page.host.hidden, false);
  assert.ok(page.host.querySelector("canvas").context2d,
    "the Canvas fallback took over");
  assert.strictEqual(page.fallback.hidden, true);
  assert.strictEqual(page.sandbox.previewState.structureMode, "",
    "one unrenderable file does not force every later file into 2D");
  assert.strictEqual(pills[1].classList.contains("is-active"), true,
    "the pill follows the view that is on screen");
  assert.strictEqual(pills[0].classList.contains("is-active"), false);
  const pillTip = pills[0].getAttribute("data-tooltip") || "";
  assert.ok(/could not be drawn in 3D/.test(pillTip),
    "the idle 3D pill explains why: " + pillTip);
  assert.ok(/for this file only/.test(pillTip),
    "and promises the fallback is per file: " + pillTip);
  assert.strictEqual(pills[0].title, "",
    "the popover replaces the native title, it does not add to it");

  /* The next file still mounts 3D WebGL, proving the fallback was per-file. */
  page.sandbox.window.$3Dmol = {
    createViewer(host) {
      page.created.push({ host });
      return page.viewer;
    }
  };
  await mount(page, WATER, ".xyz");
  assert.strictEqual(page.created.length, 2, "the next file opens in 3Dmol");
  assert.strictEqual(page.viewer.models.length, 1, "the next file is parsed");
  assert.strictEqual(page.status.hidden, true, "no fallback note for a good file");
}


/** A GPU process crash mid-session: ``webglcontextlost`` on the 3Dmol canvas. */
async function contextLost() {
  const page = createPage();
  page.sandbox.window.$3Dmol = {
    createViewer(host) {
      page.created.push({ host });
      page.viewerCanvas = element("canvas");
      host.appendChild(page.viewerCanvas);
      return page.viewer;
    }
  };
  await mount(page, WATER, ".xyz");
  assert.strictEqual(page.created.length, 1, "3Dmol mounted first");
  const watcher = page.viewerCanvas.listeners.find(
    (entry) => entry.type === "webglcontextlost"
  );
  assert.ok(watcher, "webglcontextlost is watched on the rendered canvas");
  watcher.handler({ type: "webglcontextlost", preventDefault() {} });
  drain(page);
  assert.strictEqual(
    page.status.textContent,
    "Switched to 2D Canvas fallback (WebGL unavailable or lost)"
  );
  assert.strictEqual(page.viewer.destroyed, true, "the dead viewer is torn down");
  assert.ok(page.host.querySelector("canvas").context2d, "the Canvas fallback is live");
  assert.strictEqual(page.sandbox.previewState.structureMode, "2d");
  assert.strictEqual(page.sandbox.structureWebglSupport, false,
    "the WebGL probe stays failed after a context loss");
}

/** Offline machine: the 3Dmol script errors out, the Canvas fallback takes over. */
async function libraryFailure() {
  const page = createPage({
    library: false,
    onScript: (script) => script.onerror()
  });
  await mount(page, WATER, ".xyz");
  assert.strictEqual(page.created.length, 0);
  assert.strictEqual(page.scripts.length, 1);
  assert.strictEqual(
    page.scripts[0].src,
    "https://cdn.jsdelivr.net/npm/3dmol@3.0.0/build/3Dmol-min.js"
  );
  assert.ok(/3Dmol\.js failed to load/.test(page.warnings[0] || ""));
  assert.strictEqual(
    page.status.textContent,
    "Switched to 2D Canvas fallback (3Dmol.js unavailable)"
  );
  assert.ok(page.host.querySelector("canvas").context2d);
}

/** A CDN that never answers is rejected by the load timeout, not left hanging. */
async function libraryTimeout() {
  const page = createPage({ library: false });
  page.sandbox.mountPreviewStructure({ content: WATER }, ".xyz", null);
  await tick(2);
  assert.strictEqual(page.timers.length, 1, "a load timeout is armed");
  assert.strictEqual(page.timers[0].delay, page.sandbox.PREVIEW_3DMOL_TIMEOUT_MS);
  page.timers[0].callback();
  await tick(2);
  drain(page);
  assert.ok(/timed out/.test(page.warnings[0] || ""), "the timeout is logged");
  assert.strictEqual(
    page.status.textContent,
    "Switched to 2D Canvas fallback (3Dmol.js unavailable)"
  );
  assert.ok(page.host.querySelector("canvas").context2d);
}


/** No WebGL and no 2D context either: the raw text is the last resort. */
async function canvasUnavailable() {
  const page = createPage({ gl: () => null, context2d: false });
  await mount(page, WATER, ".xyz");
  assert.strictEqual(page.host.hidden, true, "the empty canvas host is hidden");
  assert.strictEqual(page.fallback.hidden, false, "the raw structure is revealed");
  assert.ok(/2D Canvas fallback could not start/.test(page.status.textContent));
  assert.ok(/raw structure/.test(page.status.textContent));
}

/** A CIF with element labels but no coordinate columns cannot be drawn. */
async function noCoordinates() {
  const page = createPage();
  const cif = "data_x\nloop_\n_atom_site_label\n_atom_site_type_symbol\nC1 C\nO1 O\n";
  await mount(page, cif, ".cif");
  assert.strictEqual(page.host.hidden, true);
  assert.strictEqual(page.fallback.hidden, false);
  assert.ok(/No atom coordinates/.test(page.status.textContent));
  assert.strictEqual(page.created.length, 0);
}

/** Teardown and record switches leave no listener, frame or observer behind. */
async function canvasCleanup() {
  const page = createPage({ gl: () => null });
  await mount(page, WATER, ".xyz");
  const canvas = page.host.querySelector("canvas");
  assert.strictEqual(page.observers.length, 1, "a ResizeObserver watches the host");
  assert.ok(canvas.listeners.length >= 7, "pointer, wheel and menu listeners exist");

  /* Switching the record must release the previous canvas first. */
  await mount(page, PDB, ".pdb");
  assert.strictEqual(canvas.listeners.length, 0, "the old canvas listeners are gone");
  assert.strictEqual(page.observers[0].disconnected, true, "the old observer is cut");

  const next = page.host.querySelector("canvas");
  assert.notStrictEqual(next, canvas, "a fresh canvas is mounted for the new file");
  const framesBefore = page.frames.length;
  next.fire("wheel", { deltaY: -120 }); /* queues one frame, left unpainted */
  assert.ok(page.frames.length > framesBefore, "the wheel queued a repaint");
  page.sandbox.destroyPreviewStructure();
  assert.strictEqual(page.sandbox.structureCanvasView, null, "no canvas view survives");
  assert.strictEqual(page.observers[1].disconnected, true);
  assert.strictEqual(next.listeners.length, 0);
  assert.strictEqual(page.host.innerHTML, "", "the host is emptied on teardown");
  assert.ok(page.cancelled.length >= 1, "a pending animation frame was cancelled");
}

/** A structure past the cap still mounts: the canvas stays clean of prose, the
    Labels checkbox is disabled and the compact Capped pill reports the counts. */
async function largeStructure() {
  const page = createPage({ gl: () => null });
  const lines = ["2600", "grid"];
  for (let i = 0; i < 2600; i += 1) {
    lines.push("C " + (i % 20) + " " + Math.floor(i / 20) + " 0");
  }
  await mount(page, lines.join("\n"), ".xyz");
  assert.ok(page.host.querySelector("canvas").context2d.count("arc") > 0,
    "the capped canvas still drew atoms");

  const note = findNode(page.host, (n) => n.className === "preview-structure-note");
  assert.ok(/software fallback/.test(note.textContent),
    "the note keeps the short control hint: " + note.textContent);
  assert.ok(!/Drawing the first|of \d+ atoms/.test(note.textContent),
    "the limits moved out of the canvas prose: " + note.textContent);

  const labelsBox = findNode(page.host, (n) => n.className === "preview-check");
  const labels = findNode(page.host, (n) =>
    n.getAttribute("data-structure-labels") === "true");
  assert.strictEqual(labels.disabled, true,
    "Labels is disabled above PREVIEW_CANVAS_LABEL_MAX_ATOMS");
  assert.strictEqual(labels.checked, false, "and it starts unchecked");
  const offTip = labelsBox.getAttribute("data-tooltip") || "";
  assert.ok(/1000 atoms/.test(offTip),
    "the label tooltip names the limit: " + offTip);
  assert.ok(/hover an atom to inspect/.test(offTip),
    "and points at the alternative");
  assert.strictEqual(labelsBox.title, "",
    "the checkbox tooltip is the popover, not a native title");
  assert.strictEqual(labelsBox.classList.contains("is-disabled"), true,
    "the label reads as disabled");

  const capped = findNode(page.host, (n) =>
    n.getAttribute("data-structure-capped") === "true");
  assert.ok(capped, "a compact Capped pill marks the limit");
  assert.strictEqual(capped.textContent, "Capped", "the pill stays one word");
  assert.ok(/2500 of 2600/.test(capped.getAttribute("data-tooltip") || ""),
    "the exact counts live in its tooltip: " + capped.getAttribute("data-tooltip"));
  assert.strictEqual(capped.classList.contains("tip-mark"), true,
    "the pill shows the dotted discoverability cue");
}

/** A realistic protein-sized file (363 atoms) keeps Labels enabled and gets the
 *  plain tooltips, with no Capped pill since no limit bites. */
async function labelLimits() {
  const page = createPage({ gl: () => null });
  const lines = ["363", "tpaca"];
  for (let i = 0; i < 363; i += 1) {
    lines.push("C " + (i % 19) * 1.4 + " " + Math.floor(i / 19) * 1.4 + " 0");
  }
  await mount(page, lines.join("\n"), ".xyz");

  const labelsBox = findNode(page.host, (n) => n.className === "preview-check");
  const labels = findNode(page.host, (n) =>
    n.getAttribute("data-structure-labels") === "true");
  assert.strictEqual(labels.disabled, false,
    "Labels stays enabled below PREVIEW_CANVAS_LABEL_MAX_ATOMS");
  assert.ok(/1000 atoms/.test(labelsBox.getAttribute("data-tooltip") || ""),
    "the enabled tooltip still states the ceiling: " +
    labelsBox.getAttribute("data-tooltip"));
  assert.strictEqual(findNode(page.host, (n) =>
    n.getAttribute("data-structure-capped") === "true"), null,
    "no Capped pill when nothing is capped");

  /* The 2D pill tooltip documents the caps without touching the canvas. */
  const pillTitle = page.sandbox.PREVIEW_CANVAS_NOTE_TITLE;
  assert.ok(/2500 atoms/.test(pillTitle) && /7500 inferred bonds/.test(pillTitle) &&
    /labels up to 1000 atoms/.test(pillTitle), "the 2D pill tooltip: " + pillTitle);
}


/** Style, rotation, zoom, pan, hover, labels and reset on the 2D Canvas. */
async function canvasInteraction() {
  const page = createPage({ gl: () => null });
  await mount(page, WATER, ".xyz");
  const sandbox = page.sandbox;
  const canvas = page.host.querySelector("canvas");
  const ctx = canvas.context2d;

  /* The style selector repaints the live canvas (no re-parse, no new canvas). */
  const fills = ctx.count("fill");
  sandbox.previewState.structureStyle = "sphere";
  sandbox.applyPreviewStructureStyle();
  drain(page);
  assert.strictEqual(page.host.querySelector("canvas"), canvas, "same canvas");
  assert.ok(ctx.count("fill") > fills, "Spacefill repainted the spheres");
  sandbox.previewState.structureStyle = "line";
  sandbox.applyPreviewStructureStyle();
  drain(page);
  sandbox.previewState.structureStyle = "ballstick";
  sandbox.applyPreviewStructureStyle();
  drain(page);

  /* Drag rotates: another frame is painted at a new orientation. */
  const clears = ctx.count("clearRect");
  canvas.fire("pointerdown", { clientX: 10, clientY: 10 });
  canvas.fire("pointermove", { clientX: 70, clientY: 30 });
  canvas.fire("pointerup", { clientX: 70, clientY: 30 });
  drain(page);
  assert.ok(ctx.count("clearRect") > clears, "dragging repainted the view");

  /* Wheel zooms, shift-drag pans: both repaint. */
  const beforeZoom = ctx.count("clearRect");
  canvas.fire("wheel", { deltaY: -120 });
  drain(page);
  assert.ok(ctx.count("clearRect") > beforeZoom, "the wheel zoomed");
  const beforePan = ctx.count("clearRect");
  canvas.fire("pointerdown", { clientX: 40, clientY: 40, shiftKey: true });
  canvas.fire("pointermove", { clientX: 80, clientY: 60, shiftKey: true });
  canvas.fire("pointerup", { clientX: 80, clientY: 60, shiftKey: true });
  drain(page);
  assert.ok(ctx.count("clearRect") > beforePan, "shift-drag panned");

  /* The overlay carries the Labels checkbox and the Reset view button. */
  assert.ok(findNode(page.host, (n) => n.className === "preview-structure-tip"),
    "the inspection tip exists");
  assert.ok(findNode(page.host, (n) =>
    n.getAttribute("data-structure-reset") === "true"),
    "the reset control exists");
}

/** Hover inspection, the element labels and the reset that clears the tip. */
async function canvasHover() {
  const page = createPage({ gl: () => null });
  await mount(page, WATER, ".xyz");
  const sandbox = page.sandbox;
  const canvas = page.host.querySelector("canvas");
  const ctx = canvas.context2d;
  const tip = findNode(page.host, (n) => n.className === "preview-structure-tip");
  const labels = findNode(page.host, (n) =>
    n.getAttribute("data-structure-labels") === "true");

  /* The mount paints the initial view with these very numbers in paint(). */
  const atoms = sandbox.previewStructureModel(WATER, ".xyz", false).atoms;
  const center = sandbox.previewStructureCenter(atoms);
  const extent = sandbox.previewStructureExtent(atoms, center);
  const view = {
    matrix: sandbox.previewRotationMatrix(0.55, -0.32),
    scale: (460 * 0.42) / extent,
    camera: sandbox.PREVIEW_CANVAS_CAMERA * extent,
    cx: 320,
    cy: 230,
    panX: 0,
    panY: 0,
    center: center
  };
  const point = sandbox.previewProjectAtom(atoms[0], view);
  canvas.fire("pointermove", { clientX: point.x, clientY: point.y });
  assert.strictEqual(tip.hidden, false, "hovering an atom shows the tip");
  assert.strictEqual(tip.textContent, "O #0  (0.000, 0.000, 0.000)");
  assert.ok(/^O #0 {2}\(-?[\d.]+, -?[\d.]+, -?[\d.]+\)$/.test(tip.textContent),
    "element, index and coordinates are reported");

  /* The Labels checkbox paints element symbols on the spheres. */
  assert.ok(labels, "the Labels checkbox exists");
  labels.checked = true;
  labels.fire("change");
  drain(page);
  assert.ok(ctx.count("fillText") > 0, "labels were painted");
  labels.checked = false;
  labels.fire("change");
  drain(page);

  const reset = findNode(page.host, (n) =>
    n.getAttribute("data-structure-reset") === "true");
  reset.fire("click");
  drain(page);
  assert.strictEqual(tip.hidden, true, "Reset view clears the inspection tip");

  const note = findNode(page.host, (n) => n.className === "preview-structure-note");
  assert.ok(/software fallback/.test(note.textContent),
    "the Canvas view states it is a software fallback");
  assert.ok(/Drag to rotate/.test(note.textContent), "the gestures are documented");
}


/** The toolbar offers the renderer switch and explains a missing WebGL. */
async function toolbarHtml() {
  const page = createPage({ gl: () => null });
  const sandbox = page.sandbox;
  const html = sandbox.renderPreviewStructure(
    { content: WATER }, { key: "water.xyz" }, ".xyz"
  );
  assert.ok(/aria-label="3D WebGL or 2D Canvas renderer"/.test(html),
    "the renderer switch is labelled");
  assert.ok(/data-structure-mode="2d" class="is-active"/.test(html),
    "2D Canvas is highlighted when WebGL is refused");
  assert.ok(/data-structure-mode="3d" class="" data-tooltip="No usable WebGL /
    .test(html), "the 3D pill explains why it is off");
  assert.ok(/data-structure-style="style"/.test(html), "the style selector stays");
  assert.strictEqual(sandbox.previewStructureActiveMode(), "2d");

  const htmlish = createPage().sandbox.renderPreviewStructure(
    { content: WATER }, { key: "water.xyz" }, ".xyz"
  );
  assert.ok(/data-structure-mode="3d" class="is-active"/.test(htmlish),
    "3D WebGL is the default when the probe succeeds");
  assert.ok(/data-structure-mode="3d" class="is-active" data-tooltip="[^"]*WebGL/
    .test(htmlish), "the working 3D pill still explains what it renders");
  assert.ok(!/data-tooltip="No usable WebGL/.test(htmlish),
    "a working WebGL is never labelled unavailable");
  assert.ok(!/title=/.test(html + htmlish),
    "the toolbar carries no native title, only the popover attribute");
  /* Every structure tooltip comes from the one glossary file. */
  assert.strictEqual(
    sandbox.PREVIEW_CANVAS_NOTE_TITLE, sandbox.uiTip("viewer.canvas2d"),
    "the 2D Canvas pill reads its tooltip from the glossary");
  assert.strictEqual(
    sandbox.PREVIEW_WEBGL_RETRY_NOTE, sandbox.uiTip("viewer.threeDUnavailable"),
    "the unavailable note reads its tooltip from the glossary");
}

/** Clicking the pills switches renderer and re-renders from the payload. */
async function manualToggle() {
  let webglOn = false;
  const page = createPage({
    gl: () => (webglOn ? { getExtension: () => null } : null)
  });
  const sandbox = page.sandbox;
  sandbox.initPreview();
  const renders = [];
  sandbox.renderPreviewPayload = (...args) => renders.push(args);

  const body = sandbox.previewEls.body;
  const pill = (value) => {
    const node = element("button");
    node.setAttribute("data-structure-mode", value);
    return node;
  };
  const pills = [pill("3d"), pill("2d")];
  body.querySelectorAll = (selector) =>
    (selector === "[data-structure-mode]" ? pills : []);
  const click = (button) => {
    body.fire("click", {
      target: {
        closest: (selector) =>
          (selector === "[data-structure-mode]" ? button : null)
      }
    });
  };

  assert.strictEqual(sandbox.previewStructureActiveMode(), "2d");
  click(pill("2d"));
  assert.strictEqual(sandbox.previewState.structureMode, "2d");
  assert.strictEqual(renders.length, 1, "choosing a renderer re-renders");
  click(pill("2d"));
  assert.strictEqual(renders.length, 1, "the active renderer is a no-op");

  /* An explicit 3D click is the one retry: the probe runs again. */
  webglOn = true;
  click(pill("3d"));
  assert.strictEqual(sandbox.previewState.structureMode, "3d");
  assert.strictEqual(sandbox.previewStructureWebglSupport(), true,
    "the WebGL probe is retried on an explicit 3D click");
  assert.strictEqual(sandbox.previewStructureActiveMode(), "3d");
  assert.strictEqual(renders.length, 2);

  /* The mode is reflected on the pills without another full render. */
  sandbox.setPreviewStructureModeUi("2d", "");
  assert.strictEqual(pills[1].classList.contains("is-active"), true);
  assert.strictEqual(pills[0].classList.contains("is-active"), false);
}


/** `uiTooltipAttr()` already carries its own leading space and its closing quote,
 *  so a tag that writes `' '` or `'"'` around it renders a malformed
 *  `data-tooltip="...""` the browser silently drops. */
async function tooltipAttrQuotes() {
  const page = createPage();
  const sandbox = page.sandbox;
  const columns = ["name", "n"];
  const rows = [["a", 1], ["b", 2]];
  const rendered = [
    ["profile", sandbox.renderPreviewProfile(columns, rows)],
    ["chart controls", sandbox.renderPreviewChartControls(columns, rows)],
    ["zip listing", sandbox.renderPreviewZip({
      entries: [{ name: "a.csv", ext: "csv", previewable: true }],
      entry_count: 1,
      archive_format: "zip",
      archive_bytes: 2048
    })]
  ];
  for (const [name, html] of rendered) {
    assert.ok(/data-tooltip="/.test(html),
      name + " keeps its tooltips: " + html);
    assert.ok(!/data-tooltip="[^"]*""/.test(html),
      name + " closes the attribute exactly once: " + html);
    assert.ok(!/<[a-z]+  /.test(html),
      name + " leaves no doubled space in a tag: " + html);
    assert.ok(!/title=/.test(html),
      name + " carries no native title: " + html);
  }
  assert.ok(/<th data-tooltip="[^"]+">Type<\/th>/.test(rendered[0][1]),
    "a profiled header is one well-formed attribute");
  assert.ok(/<label class="preview-check" data-tooltip="[^"]+">/.test(rendered[1][1]),
    "the Log Y label is one well-formed attribute");
  assert.ok(/<label class="preview-check" data-tooltip="[^"]+">/.test(rendered[2][1]),
    "the Previewable only label is one well-formed attribute");
}


const CHECKS = [
  ["coordinate parsers (.xyz / .pdb / .cif)", coordinateParsers],
  ["bond inference and the large-structure cap", bondInference],
  ["2D projection math", projectionMath],
  ["3Dmol.js release pin", pinnedLibrary],
  ["WebGL probe releases, rejects and caches", webglProbe],
  ["WebGL refused: automatic 2D Canvas fallback", webglUnavailable],
  ["container laid out later, then torn down", deferredUntilVisible],
  ["numbered XYZ site labels", numberedLabels],
  ["a 3Dmol render throw: per-file Canvas fallback", creationFailure],
  ["webglcontextlost mid-session", contextLost],
  ["3Dmol.js offline: 2D Canvas fallback", libraryFailure],
  ["3Dmol.js never answers: timeout fallback", libraryTimeout],
  ["no 2D context either: raw text", canvasUnavailable],
  ["no coordinates in the file: raw text", noCoordinates],
  ["Canvas style, rotate, zoom and pan", canvasInteraction],
  ["Canvas hover, labels and reset", canvasHover],
  ["Canvas teardown and record switch", canvasCleanup],
  ["huge structure stays capped and tooltipped", largeStructure],
  ["363-atom file keeps Labels enabled", labelLimits],
  ["toolbar renderer pills", toolbarHtml],
  ["manual 3D WebGL / 2D Canvas toggle", manualToggle],
  ["well-formed data-tooltip attributes", tooltipAttrQuotes]
];

async function main() {
  const failed = [];
  for (const [name, run] of CHECKS) {
    try {
      await run();
      console.log("ok   " + name);
    } catch (error) {
      failed.push({ name, error });
      console.log("FAIL " + name);
    }
  }
  if (failed.length) {
    for (const failure of failed) {
      console.error("\n--- " + failure.name + " ---");
      console.error(failure.error && failure.error.stack
        ? failure.error.stack
        : String(failure.error));
    }
    console.error("\n" + failed.length + " of " + CHECKS.length +
      " preview structure checks failed");
    process.exit(1);
  }
  /* Same closing line as the other node harnesses: tests/test_preview_and_api.py
     asserts on it, so a silent early exit cannot pass for a green run. */
  console.log("preview structure guards: ok");
}

main().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
});


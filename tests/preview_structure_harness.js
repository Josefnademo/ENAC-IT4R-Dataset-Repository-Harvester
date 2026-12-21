/* Offline guard test for the 3Dmol structure mount of frontend/preview.js.
 *
 * Run by tests/test_preview_and_api.py (``node tests/preview_structure_harness.js``):
 * no browser, no network and no GPU. The overlay script is evaluated in a ``vm``
 * context whose ``document``/``window`` stubs record what the mount asks for, so
 * the WebGL probe, the layout wait, the numbered-label normalisation and the
 * context release are asserted without a CDN download.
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
const WATER = "2\nwater\nO 0 0 0\nH 0 0 1\n";

/** Minimal DOM element: the mount reads ids, sizes, classes and the canvas. */
function element(id) {
  return {
    id,
    hidden: false,
    textContent: "",
    innerHTML: "",
    clientWidth: 640,
    clientHeight: 460,
    canvas: null,
    classList: { add() {} },
    querySelector(selector) {
      return selector === "canvas" ? this.canvas : null;
    }
  };
}

/** One script page; ``glFactory`` answers every ``canvas.getContext()`` call. */
function createPage(glFactory) {
  const elements = {
    "preview-structure": element("preview-structure"),
    "preview-structure-status": element("preview-structure-status"),
    "preview-structure-raw": element("preview-structure-raw")
  };
  const page = {
    elements,
    host: elements["preview-structure"],
    status: elements["preview-structure-status"],
    fallback: elements["preview-structure-raw"],
    frames: [],
    warnings: [],
    created: [],
    viewer: null,
    sandbox: null
  };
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
      createElement: (tag) => (tag === "canvas"
        ? { getContext: (kind) => glFactory(kind) }
        : element(tag))
    },
    window: {
      requestAnimationFrame: (callback) => page.frames.push(callback),
      setTimeout: (callback) => callback()
    }
  };
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox, { filename: "frontend/preview.js" });
  page.sandbox = sandbox;
  sandbox.previewEls = { body: { contains: () => true } };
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
  sandbox.window.$3Dmol = {
    createViewer(host, config) {
      page.created.push({ host, config });
      return page.viewer;
    }
  };
  return page;
}

/** Let the resolved ``load3Dmol()`` promise and its ``.then`` callbacks run. */
const settle = () => new Promise((resolve) => setImmediate(resolve));

function drain(page) {
  while (page.frames.length) {
    page.frames.shift()();
  }
}

/** A browser that refuses every WebGL context: the 3Dmol 3.0.0 crash case. */
async function webglUnavailable() {
  const page = createPage(() => null);
  page.sandbox.mountPreviewStructure({ content: WATER }, ".xyz", null);
  await settle();
  drain(page);
  assert.strictEqual(page.created.length, 0, "3Dmol is never created without WebGL");
  assert.strictEqual(page.host.hidden, true, "the canvas host is hidden");
  assert.strictEqual(page.fallback.hidden, false, "the raw structure is revealed");
  const message = page.status.textContent;
  assert.ok(/WebGL/.test(message), "the banner names WebGL: " + message);
  assert.ok(/hardware acceleration/.test(message), "the banner mentions hardware acceleration");
  assert.ok(!/clearDepth/.test(message), "the raw TypeError never reaches the banner");
  assert.ok(/WebGL/.test(page.warnings[0] || ""), "the refusal is logged with console.warn");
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
  const page = createPage(() => ({
    getExtension: (name) => (name === "WEBGL_lose_context" ? { loseContext() {} } : null)
  }));
  page.host.canvas = viewerCanvas;
  page.host.clientWidth = 0;
  page.host.clientHeight = 0;
  page.sandbox.mountPreviewStructure({ content: WATER }, ".xyz", null);
  await settle();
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
  const page = createPage(() => ({ getExtension: () => null }));
  const content = "2\nsandwich\nNi1 0 0 0\nNi2 1 0 0\n";
  page.sandbox.mountPreviewStructure({ content }, ".xyz", null);
  await settle();
  drain(page);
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

/** A viewer that still throws reports the real error and falls back to raw. */
async function creationFailure() {
  const page = createPage(() => ({ getExtension: () => null }));
  page.sandbox.window.$3Dmol = {
    createViewer() {
      throw new Error("error creating viewer: driver refused the context");
    }
  };
  page.sandbox.mountPreviewStructure({ content: WATER }, ".xyz", null);
  await settle();
  drain(page);
  assert.strictEqual(page.host.hidden, true);
  assert.strictEqual(page.fallback.hidden, false);
  assert.ok(/could not draw this structure/.test(page.status.textContent));
  assert.ok(/driver refused the context/.test(page.status.textContent));
  assert.ok(
    /3Dmol preview could not draw this structure/.test(page.warnings[0] || ""),
    "the real error is logged"
  );
}

(async function main() {
  await webglUnavailable();
  await deferredUntilVisible();
  await numberedLabels();
  await creationFailure();
  console.log("preview structure guards: ok");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exitCode = 1;
});

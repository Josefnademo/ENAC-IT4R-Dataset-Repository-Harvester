# ENAC-IT4R Dataset & Repository Harvester (v1.5)

A local, dependency-light web application for **EPFL ENAC-IT4R** that harvests research
outputs published in **Infoscience (DSpace 7 REST API)** and the **Zenodo EPFL community**,
normalizes them into one record model, persists them in SQLite plus a JSON mirror, and
explores them through an EPFL-styled dashboard. Nothing is scraped from HTML and no
credentials are used: both repositories are queried through their public APIs, anonymously,
within their published rate limits.

| Capability | Detail |
|---|---|
| Resource typing | Datasets (incl. every COAR dataset subtype), Software, Models & Workflows, Other research products, or All Works |
| Date windows | Free `From` / `To` pickers plus 7 / 14 / 30 / 90 days, 1 year and All-time presets |
| Cross-repository merge | Records sharing a normalized DOI are merged; Infoscience wins on labs/PIs/hierarchy, Zenodo on file inventory and code links |
| Delta sync | Every upsert is classified `new`, `updated` or `unchanged` (tracked-field comparison in SQLite) |
| Metadata richness | Authors, ORCIDs, EPFL lab acronyms, parent organizations, unit managers (PIs), funding, keywords, licence, access rights, DOI, file count/size/extensions, linked code repository |
| Local-first UI | The browser only reads SQLite; upstream calls happen on **Run Scraper (Live API)** and on an explicit **Preview Data** request; CSV/JSON exports; a live console streams every scraper log line (1.5 s polling while busy, 10 s idle, paused while hidden) |
| In-browser preview | **Preview Data** opens an overlay that renders CSV/TSV/XLSX tables (Table / Profile / Chart / Map), notebooks, JSON, GeoJSON maps, molecular structures in 3D, PDFs, images, TIFF/GeoTIFF rasters, video, source code, text/Markdown and searchable ZIP/TAR lists — never downloading a multi-GB archive (§5) |

---

## 1. Directory layout

```
run.py / tasks.py             CLI entry point (dashboard + single-instance handshake, headless harvest)
                              and task runner (run / test / check / harvest / build / clean)
ENAC-IT4R-Harvester.spec      PyInstaller recipe for the desktop launcher (.exe / .app)
assets/                       icon.ico (256…16 px, 48 px included) + icon.icns, embedded by the spec;
                              seed/orgunits.json = committed OrgUnit seed snapshot, bundled as data
Makefile                      the same targets for shells that have make
requirements.txt              requests only — requirements-build.txt: pyinstaller only (build-time)
.github/workflows/build-desktop.yml   CI: QA gate, Windows/macOS zips, GitHub Release on v* tags
backend/                      config.py, models.py, audit.py, orgunits.py, preview.py, harvester.py,
                              storage.py, logger.py, server.py, scrapers/zenodo.py, scrapers/infoscience.py
frontend/                     index.html, styles.css, glossary.js, preview.js, app.js (no build step)
tests/                        offline unittest suite (models, storage, launcher, preview, API, optional E2E)
docs/                         TECHNICAL_ARCHITECTURE.md + recon/ (Phase 1 probe artefacts)
data/                         harvester.db + dataset_cache.json + orgunits.json (generated, git-ignored)
```

---

## 2. Run it

Prerequisites: Python 3.9+, outbound HTTPS to `zenodo.org` and `infoscience.epfl.ch`, and
`requests` — the only third-party dependency (`pip install -r requirements.txt`).

```bash
python run.py                 # http://127.0.0.1:8080/ (8081… if 8080 is taken)
python run.py --port 9000 --open
python run.py --no-open       # never launch a browser
python run.py --harvest --days 7                    # headless: --days N or --from/--to
python run.py --harvest --days 365 --type dataset   # --type: dataset|software|model_workflow|other|all
python run.py --harvest --from 2026-01-01 --to 2026-03-31 --type software
python run.py --audit         # read-only: stored-row partition + Zenodo/Infoscience overlap
python run.py --orgunits      # refresh data/orgunits.json (EPFL OrgUnit registry) and print its diff
python run.py --orgunits --orgunits-from dump.json --orgunits-diff   # offline, report only
```

The dashboard binds the first free port in `8080 … 8099` and prints the URL it uses. The
first launch shows an empty state until a harvest is executed from the UI, and reloading the
page never calls the upstream APIs.

`--audit` prints the closed partition of the stored rows — `stored = Zenodo-only +
Infoscience-only + merged + other/unknown`, plus the inclusive `Zenodo total` /
`Infoscience total` — and the overlap audit: an identical DOI is the only proof that one
record lives in both repositories, while a Zenodo concept/version DOI pair or a bare
title+year collision is reported as an unverified candidate and never merged. The dashboard
shows the same partition as two labelled lines — `View` (the current filter) and `Database`
(the whole SQLite store, with the inclusive per-source totals and the snapshot time); see
`docs/TECHNICAL_ARCHITECTURE.md` §5.3.

`--orgunits` rebuilds the local EPFL organisational registry from the Infoscience OrgUnit discover
endpoint into `data/orgunits.json` and prints the diff against the stored snapshot;
`--orgunits-from <dump.json>` reads a local dump offline, `--orgunits-diff` reports only, and the
committed `assets/seed/orgunits.json` answers when `data/orgunits.json` is absent (offline default).
The **Organisation filters** block is a collapsed `<details>`; see `docs/TECHNICAL_ARCHITECTURE.md` §5.4.

Every metric, count, timestamp, filter, toggle, button, badge, card field and viewer control
carries a one-glance tooltip (what it shows, in a sentence or two). The prose lives in one file,
`frontend/glossary.js`: `index.html` points at a key with `data-tip`, `app.js` and `preview.js`
read the same entries through `uiTip()`, and all of it is painted by ONE custom popover
(`#ui-tooltip`, driven by `data-tooltip`) instead of native `title` bubbles, so a dotted
underline marks what is worth hovering. The header `?` button opens a read-only panel with a
search box, rendered from those very same entries.

| Command | Equivalent | Action |
|---|---|---|
| `make run` | `python tasks.py run` | Start the dashboard |
| `make test` | `python tasks.py test` | Full regression suite (`python -m unittest discover -s tests -v`) |
| `make check` | `python tasks.py check` | `compileall`, `node --check` on every frontend script, then the tests |
| `make harvest` | `python tasks.py harvest` | Seven-day dataset harvest, headless |
| `make audit` | `python tasks.py audit` | Read-only partition + Zenodo/Infoscience overlap audit |
| `make orgunits` | `python tasks.py orgunits` | Refresh `data/orgunits.json` (EPFL OrgUnit registry) and print the diff |
| `make build` | `python tasks.py build` | Package `dist/ENAC-IT4R-Harvester-<os>.zip` (`--seed-data` ships `data/`) |
| `make clean` | `python tasks.py clean` | Remove `__pycache__/` and stray `.pyc` files |

### Tests

The suite runs offline with no third-party runner; `python tasks.py check` adds `compileall`
(including `tasks.py`) and `node --check` and is the gate to pass before a commit.

| Module | Covers |
|---|---|
| `tests/test_models_and_storage.py` | Normalization/typing/file-summary helpers, delta detection, superset DOI merge, JSON mirror rewrites, per-scope run retention, the desktop packaging contract (frozen paths, port fallback, banner, single-instance handshake) and the release contract (committed icons, spec wiring, favicon, workflow labels, artefact retention, lint-suppression guard) |
| `tests/test_harvester.py` | Funding de-duplication, the shared `Retry-After` reader, unbounded pagination, automatic date splitting above 10 000 hits, 429 retry/back-off, `last_run.id` parity with `harvest_runs` |
| `tests/test_preview_and_api.py` | SSRF allow-list, `PREVIEW_REGISTRY`, the shared byte parsers (CSV/XLSX/notebook/GeoJSON/text/TIFF), in-memory ZIP and TAR inspection, the 1 MB partial TAR listing, `_fetch_bytes` salvage + deadline, TIFF decoding, GeoJSON sampling and stream recovery, EPSG:2056/21781/3857/27700 → WGS84 reprojection with the unknown-CRS guard, and live `create_server(port=0)` round-trips for every endpoint plus `/favicon.ico` |
| `tests/test_e2e_playwright.py` | Optional Chromium walkthrough of cards, search and the preview modal; auto-skipped unless `playwright` is installed (`pip install playwright`, then `playwright install chromium`) |
| `tests/test_orgunits.py` | The OrgUnit registry: snapshot parsing, tree resolution and diff, the strict matching pipeline with `match_status`, override → bundled-seed precedence, `/api/data` + `/api/harvest` + mirror annotation, and the offline `tests/orgfilter_harness.js` run in node |
| `tests/test_ui_glossary.py` | The tooltip layer (`frontend/glossary.js` + `#ui-tooltip`): the header `?` button, the hidden `#glossary-panel` and its search row, the `glossary.js` → `preview.js` → `app.js` load order, the static `data-tip` references, no native `title` left in the markup, and the offline `tests/glossary_harness.js` (every entry complete, ASCII and ≤ 95 characters — 150 for the six allowlisted entries that spell out live counts, every `data-tip` and `uiTip()` reference resolving, the panel printing the very same tips, the search dropping empty sections, `applyUiGlossary()` writing `data-tooltip` and never a `title`, and the popover's hover delay, clamping, flip and dismiss paths) |

---

## 3. Standalone desktop app (Windows & macOS)

`dist/ENAC-IT4R-Harvester-<os>.zip` (release artefact or CI run) unzips to a zero-install
launcher: `ENAC-IT4R-Harvester.exe` (Windows 10/11, one file, no installer) or
`ENAC-IT4R-Harvester.app` (macOS 11+, **right-click → Open** the first time — Gatekeeper
blocks an unnotarised app on a plain double-click). The console window is the application
shell: it streams the log, prints `ENAC-IT4R Harvester running at http://127.0.0.1:8080 —
close this window to stop`, and closing it stops the server; on Windows it is titled
`ENAC-IT4R Dataset Harvester`.

- **Single instance** — the server writes `data/instance.json` (`{"pid","port","url"}`) once bound and removes it on shutdown; a second double-click probes `/api/status` (only a JSON body carrying this app's name counts) and re-opens the running dashboard (`ENAC-IT4R Harvester is already running at … — opened in browser.`), else the launcher probes ports 8080‑8099. `--no-open` keeps the browser closed, `--port` forces a port.
- **Data location** — a `data/` folder next to the executable wins (*portable mode*, nothing in the user profile); otherwise `%USERPROFILE%\.enac-it4r-harvester\data` (Windows) or `~/.enac-it4r-harvester/data` (macOS, always inside an `.app`). `HARVESTER_DB` / `HARVESTER_JSON_MIRROR` still override the exact paths, and the OrgUnit registry falls back to the seed snapshot bundled inside the executable (`assets/seed/orgunits.json`) until a `data/orgunits.json` override exists. `python tasks.py build --seed-data` copies `data/` next to the Windows executable for an offline demo (ignored on macOS).
- **Build** — `pip install -r requirements-build.txt` (pyinstaller, build-time only) then `python tasks.py build` → `pyinstaller --clean --noconfirm ENAC-IT4R-Harvester.spec`, producing `dist/ENAC-IT4R-Harvester.exe` / `.app` and the zip. The spec bundles `frontend/` + `assets/` as data (including the OrgUnit seed snapshot `assets/seed/orgunits.json`), lists the dynamically imported stdlib modules, keeps `console=True`, and embeds committed artwork — `assets/icon.ico` (256/128/64/48/32/16 px PNG-in-ICO) and `assets/icon.icns` (`ic08` + `ic07`) — so no Pillow or ImageMagick step is needed. The tab reuses the badge as an inline SVG favicon plus `GET /favicon.ico`, answered with `assets/icon.ico`.
- **CI** — `.github/workflows/build-desktop.yml` runs `python tasks.py check` then the build on `windows-2025` and `macos-26` for `workflow_dispatch` and every `v*` tag; each job uploads its zip as an artefact kept 30 days and tagged runs attach both zips to the GitHub Release through `softprops/action-gh-release@v2`.

---

## 4. HTTP API

| Endpoint | Purpose |
|---|---|
| `GET /api/data` | Snapshot from SQLite: `items` (plus the derived `match_method` / `match_status` / `orgunit_uuid` / `orgunit_matches` of each row when a registry snapshot exists), `count`, `partition` (closed provenance partition of the whole store), `orgunits` (registry summary: `generated_at`, `units`, `source`, `counts` — `null` without a snapshot), `last_run`, `runs`, `filters`, `default_filter`, `preview_extensions` |
| `GET /api/preview?url=<encoded_file_url>&name=<filename>[&inner=<path_inside_zip>]` | Bounded preview of one file or one member (400 outside `zenodo.org` / `infoscience.epfl.ch`, 404 unknown member, 413 over the in-memory budget, 502 repository unreachable) |
| `GET /api/record-files?id=<canonical_id>` | Rebuilds and caches the file inventory of a record stored without preview `entries` (404 non-Zenodo record, 502 Zenodo unreachable) |
| `GET /api/harvest?from=YYYY-MM-DD&to=YYYY-MM-DD&type=dataset` | One live harvest (409 when one is already running, 400 on bad input): the refreshed `items` come back annotated (`match_method` / `match_status` / `orgunit_uuid` / `orgunit_matches`) together with `orgunits` — the same registry summary `/api/data` serves — plus `partition`, `run`, `counts`, `sources` and `mirror`, so the dashboard keeps its OrgUnit state without a reload |
| `GET /api/logs?since=<cursor>` | Incremental console entries plus the new cursor |
| `GET /api/status` | Version, record count, last run, database and mirror paths |
| `GET /api/filters` | Resource taxonomy plus `preview_extensions` (the sorted `PREVIEW_REGISTRY` keys) |

---

## 5. In-browser data preview

`frontend/preview.js` (loaded after `glossary.js`, before `app.js`) owns the overlay; `GET /api/preview` reads a
hard byte budget per format, declared once in `PREVIEW_REGISTRY` (`extension or basename →
(handler_kind, byte_limit)`) and published to the UI as `preview_extensions`.

| File | Preview |
|---|---|
| `.csv`, `.tsv` | First **256 KB**, UTF-8 (latin-1 fallback), delimiter from the first 8 KB, header + at most **100 rows** (exactly 100 is complete; a real 101st row raises the banner); a numeric first row is data (`Col 1…N`) |
| `.xlsx` | Up to **4 MB**, `zipfile` + `xml.etree` only: first worksheet, shared/inline strings, numbers, booleans, sparse cells aligned by `A1` — the same table payload as CSV (Table / Profile / Chart / Map) |
| `.geojson`, `.json` | First **2 MB**; Leaflet map (lazy from unpkg, JSON fallback offline), first **1 500 features**, a > 2 MB file stream-scanned for complete features. WGS84 reprojection for LV95 (`EPSG:2056`) / LV03 (`EPSG:21781`) (also on undeclared documents), Web Mercator (`EPSG:3857`) and British National Grid (`EPSG:27700`); a declared CRS with no built-in inverse (e.g. UTM `EPSG:32632`) is never guessed — the features are listed with a property table instead of a map |
| `.pdf` | Up to **8 MB**, base64 → Blob URL in an `<iframe>` (revoked on switch/close); archive members follow the same cap |
| source code / config, `.txt`, `.md`, `.yml`, `.sha256`, `.errors` | First **256 KB** monospace (`.md` with a **Rendered \| Raw** toggle; every character escaped before formatting) |
| `.xyz`, `.pdb`, `.cif` | First **1 MB**, drawn in 3D by 3Dmol.js (lazy from jsDelivr) with Ball & Stick / Spacefill / Line, an atom + element badge bar, a **3D WebGL \| 2D Canvas** renderer switch and a **3D \| Raw** toggle. WebGL missing or lost or 3Dmol offline switch every later file to the built-in **2D Canvas** viewer (up to **2 500 atoms**, **7 500** inferred bonds, labels up to **1 000** atoms; drag to rotate, wheel to zoom, shift-drag to pan, hover for the element and coordinates, Labels, Reset view), and a file 3Dmol cannot render falls back to it for that file only, so the next structure still opens in 3D. The raw text is shown only when no renderer can start; the failing stage is named in the banner and logged in the console, and the caps are tooltips plus a **Capped** pill rather than prose on the canvas |
| `.ipynb` | First **1 MB**, reassembled as **Markdown** (code cells as fenced blocks) with the same toggle |
| `.zip` | Central directory only, over HTTP `Range` (a 17 GB archive lists with one 1 MB request): ≤ 200 entries with a **Preview** pill, path/extension search and a **Previewable only** facet; a member is read alone (≤ 10 MB uncompressed, ≤ 12 MB compressed, images ≤ 4 MB, PDFs ≤ 8 MB) under a sticky **← Back** breadcrumb; > 12 MB of metadata → 413 |
| `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tbz2`, `.tar.xz`, `.txz` | Streamed **once** under **25 MB**, expanded in memory, listed through the same table and breadcrumb (200 entries, `..`/absolute/`C:` rejected with 400, nested archives never opened); above 25 MB or cut mid-stream, only a **1 MB prefix** is read and flagged **partial listing** (nothing extractable) |
| images, `.mp4`, `.webm`, `.mov` | Images hot-linked (archive members inlined as base64, `.gif` animates); video is a native `<video controls preload="metadata">` streaming from the repository host |
| `.tif`, `.tiff` | Pure-Python decode up to **12 MB** — Deflate/PackBits/uncompressed, 8/16-bit stretched to `0..255`, WhiteIsZero inverted, PNG data URI + metadata bar; LZW or larger files keep the header card |
| `.nc`, `.zarr`, `.gpkg`, `.parquet`, `.h5`, `.rar`, `.7z`, `.bz2`, `.xz`, … | Never fetched: explicit notice plus the download link |

**Resilience** — `_fetch_bytes()` returns what arrived when a stream is cut or trickles past a 20 s wall clock (only zero bytes becomes HTTP 502) and truncation banners name the real budget through `byte_limit`. **Tabular views** — Table, Profile (per-column type, `min · mean · max` or unique counts), Chart (inline SVG, real numeric X scaling, optional `Log Y`, lines broken at gaps) and Map (a plausible lat/lon pair) re-render from the cached payload. **Session cache** — the last 40 payloads keyed by `url + "::" + inner`. **Security** — only `https://` URLs on `zenodo.org` / `infoscience.epfl.ch`, anything else **400** before a socket opens. **Inventory** — `file_summary` keeps `count`, `total_bytes`, `total_human`, `extensions` and the first **25** `entries`; older rows are filled by `GET /api/record-files`.

---

## 6. Persistence and verified upstream constraints

| Store | Path | Role |
|---|---|---|
| SQLite | `data/harvester.db` | System of record: one row per canonical id with `first_seen` / `last_seen` / `sync_status`; `harvest_runs` keeps the newest 25 executions and coalesces repeated zero-change runs |
| JSON mirror | `data/dataset_cache.json` | Human-readable snapshot of the last harvest (atomic replace) |
| OrgUnit registry | `data/orgunits.json` | Versioned snapshot of the Infoscience OrgUnit entities (`python run.py --orgunits`); never written by a harvest, only read to map records onto EPFL units — a committed copy in `assets/seed/orgunits.json` answers whenever this local override is absent |

`HARVESTER_DB` / `HARVESTER_JSON_MIRROR` override both paths and `data/` is git-ignored, so deleting it resets the app without touching configuration. The numbers below are enforced in `backend/config.py`; `docs/TECHNICAL_ARCHITECTURE.md` (§6, §7) explains each one.

| | Zenodo (InvenioRDM) | Infoscience (DSpace 7) |
|---|---|---|
| Page index | 1-based (`page=0` → HTTP 400) | 0-based |
| Page size | **25** anonymous hard cap | **100** (`size>100` silently skips records) |
| Pacing | 2 s between pages; 15 s pause when `X-RateLimit-Remaining <= 3` | 6.5 s between calls; fail fast on HTTP 429 (`Retry-After: 900`) |
| Throttling | 429 → honour `Retry-After` and retry the **same page** (3 attempts), so no record is dropped | 429 → circuit breaker, pages already fetched are kept, window reported `rate_limited` |
| Ceiling | none — the cursor follows `links.next` | none — the walk ends on `totalPages` / an empty page |
| Hit window | `hits.total > 10 000` splits the date window automatically | — |
| Safety valves | AWS WAF challenge replayed through `curl.exe`; 60 s per-request timeout | AWS WAF challenge replayed through `curl.exe`; 60 s per-request timeout |

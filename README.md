# ENAC-IT4R Dataset & Repository Harvester (v1.5)

A local, dependency-light web application for **EPFL ENAC-IT4R** that harvests research
outputs published in **Infoscience (DSpace 7 REST API)** and the **Zenodo EPFL community**,
normalizes them into one record model, persists them in SQLite plus a JSON mirror, and
explores them through an EPFL-styled dashboard.

Nothing is scraped from HTML and no credentials are used: both repositories are queried
through their public APIs, anonymously, within their published rate limits.

---

## 1. What it does

| Capability | Detail |
|---|---|
| Resource typing | Datasets (incl. every COAR dataset subtype), Software, Models & Workflows, Other research products, or All Works |
| Date windows | Free `From` / `To` date pickers plus 7 / 14 / 30 / 90 days, 1 year and All-time presets |
| Cross-repository merge | Records sharing a normalized DOI are merged; Infoscience wins on labs/PIs/hierarchy, Zenodo wins on file inventory and code links |
| Delta sync | Every upsert is classified `new`, `updated` or `unchanged` (tracked-field comparison in SQLite) |
| Metadata richness | Authors, ORCIDs, EPFL lab acronyms, parent organizations (ENAC / SB / EPFL), unit managers (PIs), funding, keywords, licence, access rights, DOI, file count/size/extensions, linked code repository |
| Local-first UI | The browser only reads SQLite; upstream calls happen exclusively on **Run Scraper (Live API)** and on an explicit **Preview Data** request |
| In-browser data preview | **Preview Data** on a card opens an overlay that renders CSV/TSV/XLSX tables (Table, Profile, Chart and Map views), Jupyter notebooks, JSON, GeoJSON maps (feature sampling, stream recovery of > 5 MB files, declared-CRS guard + automatic Swiss LV95/LV03 → WGS84 reprojection), PDFs, images (PNG/JPG/GIF/WebP/SVG), scientific TIFF/GeoTIFF rasters decoded to PNG in pure Python, native video playback (MP4/WebM/MOV), source code, text/YAML/Markdown, and a searchable file list of remote **ZIP and TAR** archives — never downloading a multi-GB archive; the previewable formats come from one declarative `PREVIEW_REGISTRY` shared by backend and UI |
| Live console | Every scraper log line is streamed into the dashboard by cursor-based polling (1.5 s during a harvest, 10 s when idle, paused while the tab is hidden) |
| Exports | CSV and JSON of the currently filtered result set |

---

## 2. Directory layout

```
.
├─ run.py                          CLI entry point (dashboard with single-instance handshake, or headless harvest)
├─ tasks.py                        task runner (run / test / check / harvest / build / clean)
├─ ENAC-IT4R-Harvester.spec        PyInstaller recipe for the desktop launcher (.exe / .app)
├─ assets/                         icon.ico (256/128/64/48/32/16 px) + icon.icns, embedded by the spec
├─ Makefile                        same targets for shells that have make
├─ requirements.txt                requests only
├─ requirements-build.txt          pyinstaller only (build-time, never a runtime dependency)
├─ .github/workflows/
│  └─ build-desktop.yml            CI: QA gate, Windows/macOS zips, GitHub Release on v*
├─ backend/
│  ├─ config.py                    verified API constraints, resource taxonomy, source/bundle paths
│  ├─ models.py                    HarvestRecord + cleaning / typing / file-summary helpers
│  ├─ preview.py                   bounded, SSRF-guarded file preview (incl. remote ZIP)
│  ├─ scrapers/zenodo.py           Zenodo (InvenioRDM) client
│  ├─ scrapers/infoscience.py      Infoscience (DSpace 7) client + WAF handling
│  ├─ harvester.py                 parallel fetch, DOI merge, persistence
│  ├─ storage.py                   SQLite + atomic JSON mirror
│  ├─ logger.py                    ring-buffer logger feeding the console
│  └─ server.py                    threading HTTP server, static + JSON API
├─ frontend/                       index.html, styles.css, preview.js, app.js (no build step)
├─ tests/                          offline unittest suite (models, storage, launcher, preview, API, optional E2E)
├─ docs/
│  ├─ TECHNICAL_ARCHITECTURE.md    end-to-end design and verified API behaviour
│  └─ recon/                       Phase 1 probe artefacts (evidence for the taxonomy)
└─ data/                           harvester.db + dataset_cache.json (generated)
```

---

## 3. Prerequisites

- Python 3.9 or newer (`python --version`)
- Outbound HTTPS access to `zenodo.org` and `infoscience.epfl.ch`
- `requests` (the only third-party dependency)

```bash
pip install -r requirements.txt
```

---

## 4. Run it

### Dashboard

```bash
python run.py                # http://127.0.0.1:8080/ (8081… if 8080 is taken)
python run.py --port 9000 --open
python run.py --no-open      # never launch a browser
```

The dashboard always binds the first free port in `8080 … 8099`, so a second
instance (or any other program holding 8080) cannot stop the app from starting; the
console prints the URL it actually uses.

The first launch shows an empty state until a harvest is executed from the UI
(**Run Scraper (Live API)**). Reloading the page never calls the upstream APIs.

### Shortcuts (`make` / `tasks.py`)

The `Makefile` wraps the everyday commands, and `tasks.py` runs the same targets on
shells without `make` (Windows PowerShell or `cmd`):

| Command | Equivalent | Action |
|---|---|---|
| `make run` | `python tasks.py run` | Start the dashboard on http://127.0.0.1:8080/ |
| `make test` | `python tasks.py test` | Run the full regression suite (`python -m unittest discover -s tests -v`) |
| `make check` | `python tasks.py check` | Compile Python, `node --check` both frontend scripts, then run the tests |
| `make harvest` | `python tasks.py harvest` | Seven-day dataset harvest, headless |
| `make build` | `python tasks.py build` | Package the desktop app into `dist/ENAC-IT4R-Harvester-<os>.zip` (`--seed-data` ships `data/`) |
| `make clean` | `python tasks.py clean` | Remove `__pycache__/` directories and stray `.pyc` files |

`make` calls `python` by default; point it at a virtual environment with
`make PYTHON=.venv/bin/python test`.

### Headless harvest (CI / cron / quick check)

```bash
python run.py --harvest --days 7
python run.py --harvest --days 365 --type dataset
python run.py --harvest --from 2026-01-01 --to 2026-03-31 --type software
```

`--type` accepts `dataset`, `software`, `model_workflow`, `other`, `all`
(default `dataset`). The command prints a summary and exits; the dashboard picks the new
records up on the next refresh.

### Tests

The regression suite runs offline and needs no third-party test runner:

```bash
python -m unittest discover -s tests -v
```

| Module | Covers |
|---|---|
| `tests/test_models_and_storage.py` | Normalization / typing / file-summary helpers, delta detection (`new` / `updated` / `unchanged`), superset DOI merge, JSON mirror rewrites, per-scope harvest-run retention, the desktop packaging contract (frozen `FRONTEND_DIR` / `DATA_DIR` resolution, port fallback, startup banner, flag-free CLI default, single-instance reuse and the `instance.json` handshake, console-title fallback) and the release contract (committed `assets/icon.ico` / `icon.icns` container parsing — 48 px entry included, spec icon wiring, the inline SVG + `/favicon.ico` tab icon, workflow runner labels, artefact retention and GitHub Release publishing), plus a guard that no source file carries a lint suppression |
| `tests/test_harvester.py` | Cross-repository funding de-duplication (one grant spelled two ways yields one badge, distinct grants survive), the `Retry-After` reader both scrapers import from `backend.scrapers`, unbounded pagination (65 Zenodo pages, 5 Infoscience pages, `max_pages` as a diagnostic override), automatic date-splitting above the 10 000-hit window, 429 retry/back-off behaviour, and the JSON-mirror `last_run.id` parity with `harvest_runs` |
| `tests/test_preview_and_api.py` | SSRF allow-list, `PREVIEW_REGISTRY` resolution (TAR/TIFF/GIF/video/scientific text), the shared byte parsers (headerless CSV, the 100-row cap boundary, stdlib `.xlsx`, `.ipynb` → Markdown, corrupt workbook, GeoJSON detected from a `.json` body), in-memory ZIP directory + member extraction (CSV, XLSX, notebook, source code, PDF, PNG, GIF, `.json` / `.geojson` map members, TIFF, nested archives), in-memory `.tar.gz` listing/members/traversal/oversize, hand-built TIFF decoding (8-bit RGB, 16-bit Deflate normalisation, PackBits, WhiteIsZero, GeoTIFF tags, LZW fallback, header-only huge raster), video/GIF dispatch, GeoJSON sampling, stream recovery of a > 5 MB truncated `FeatureCollection` and the declared-CRS guard against `EPSG::27700`, LV95/LV03 → WGS84, archive notices, and live `create_server(port=0)` round-trips for every JSON endpoint plus `GET /favicon.ico` |
| `tests/test_e2e_playwright.py` | Cards, search, keyword badges and the preview modal in Chromium — including the `Table → Profile → Chart` tabs of the parsed CSV — failing on any console or page error; the fixture dates come from `date.today()` so the card is always inside the default window. Auto-skipped unless `playwright` is installed (`pip install playwright` then `playwright install chromium`) |

The archive tests patch `_remote_file_size` and `_HttpRangeFile` with an in-memory ZIP, or
`_fetch_bytes` with an in-memory `.tar.gz`, so the remote-inspection path is exercised
byte-for-byte without contacting Zenodo, and
`/api/preview` is checked over real HTTP against a temporary SQLite database.
`python tasks.py check` runs that whole suite plus `compileall` (including `tasks.py`) and
`node --check` on both JavaScript files — the gate to pass before a commit.

---

## 5. Standalone Desktop App — Windows & macOS

The same application ships as a **zero-install launcher**: no Python, no `pip`, no
terminal. Download the zip for your platform (release artefact or CI run), unzip, and
double-click.

| Platform | Artefact | First launch |
|---|---|---|
| Windows 10/11 | `ENAC-IT4R-Harvester.exe` — one file, no installer | Double-click it. A console window opens and the dashboard opens in your default browser on the first free port (8080 → 8081 → … 8099) |
| macOS 11+ | `ENAC-IT4R-Harvester.app` — bundle | Unzip, then **right-click → Open** the first time: Gatekeeper blocks an unsigned, unnotarised app on a plain double-click. Confirm *Open*; later launches are a normal double-click |

The console window **is** the application shell: it streams the harvest and server log,
and closing it stops the server. It also prints the URL to use if the browser does not
come to the front:

```
ENAC-IT4R Harvester running at http://127.0.0.1:8080 — close this window to stop
```

`--no-open` (desktop build and source alike) suppresses the browser launch; `--port`
still forces a specific port.

### One instance at a time

The launcher is single-instance per `data/` folder. The running server writes
`data/instance.json` (`{"pid", "port", "url"}`) as soon as its socket is bound and removes
it again on shutdown (Ctrl+C, closing the console, or the normal exit path). A second
double-click therefore probes `/api/status` instead of binding another port and just
re-opens the dashboard that is already serving:

```
ENAC-IT4R Harvester is already running at http://127.0.0.1:8080 — opened in browser.
```

No second process, no second port, no second SQLite writer. The probe accepts only a JSON
answer carrying this application's name, so an unrelated program on port 8080 is never
mistaken for the harvester. If `instance.json` is missing (cleaned `data/` folder, earlier
crash, a portable copy launched from another folder) the launcher falls back to probing
ports 8080‑8099 and finds the running dashboard anyway. `--no-open` keeps the browser
closed when an instance is reused.

On Windows the console window is also titled `ENAC-IT4R Dataset Harvester`, so the
taskbar and Alt-Tab show the application name instead of the executable path.

### Where the data lives

`harvester.db` and `dataset_cache.json` must survive restarts, and an `.app` bundle is
not a writable — nor, once Gatekeeper translocates it, readable — location. The desktop
build therefore picks the first usable option:

| Situation | `data/` used |
|---|---|
| A `data/` folder sits **next to the executable** (unzipped demo folder, USB stick) | that folder — *portable mode*, nothing is written to the user profile |
| Otherwise (always the case inside a macOS `.app`) | `%USERPROFILE%\.enac-it4r-harvester\data` on Windows, `~/.enac-it4r-harvester/data` on macOS |

Both files stay in that folder across restarts and application updates.
`HARVESTER_DB` / `HARVESTER_JSON_MIRROR` still override the exact paths, and
`python run.py` from source keeps using the repository's `data/` folder.

### Shipping a pre-seeded demo

```bash
python run.py --harvest --days 30       # populate data/ with real records
python tasks.py build --seed-data       # -> dist/ENAC-IT4R-Harvester-windows.zip
```

`--seed-data` copies `data/` next to the executable, and the Windows launcher picks it
up automatically (portable mode), so the unzipped folder opens on a fully populated
dashboard with **no network access at all** — ideal for a conference demo or an offline
review. On macOS the flag is ignored: the app always writes to
`~/.enac-it4r-harvester/data`, so copy a database there to seed it.

### Building the launcher yourself

```bash
pip install -r requirements-build.txt    # pyinstaller, build-time only
python tasks.py build                    # or: make build
```

This runs `pyinstaller --clean --noconfirm ENAC-IT4R-Harvester.spec`, producing
`dist/ENAC-IT4R-Harvester.exe` (Windows) or `dist/ENAC-IT4R-Harvester.app` (macOS) and
the matching `dist/ENAC-IT4R-Harvester-<os>.zip`. The spec bundles `frontend/` as data,
lists the standard-library modules the HTTP handler and the preview parsers import
dynamically, and keeps `console=True` so logs stay visible. `requirements.txt` still
contains `requests` only: PyInstaller never reaches a runtime environment.

The icons are committed artwork rather than generated at build time: `assets/icon.ico`
(256 / 128 / 64 / 48 / 32 / 16 px, PNG-in-ICO — 48 px included so Explorer's large-icon
view keeps the badge instead of the default PyInstaller icon) and `assets/icon.icns`
(`ic08` 256 px + `ic07` 128 px). Both show an EPFL-crimson rounded badge with a white
data-node mark, so the build needs no Pillow, ImageMagick or conversion step. Windows
embeds the `.ico` in the executable, macOS the `.icns` in the `.app` bundle, and the
dashboard tab reuses the same badge: an inline SVG favicon in `frontend/index.html` plus
`GET /favicon.ico`, answered with `assets/icon.ico` by the local server.

`.github/workflows/build-desktop.yml` runs the same tasks on `windows-2025` and
`macos-26` — on `workflow_dispatch` and on every `v*` tag — right after
`python tasks.py check`. Each job uploads its zip as a workflow artefact kept for 30 days,
and tagged runs publish both zips on the GitHub Release through
`softprops/action-gh-release@v2`.

---

## 6. HTTP API

| Endpoint | Purpose |
|---|---|
| `GET /api/data` | Snapshot from SQLite: `items`, `last_run`, `runs`, `filters`, `default_filter`, `preview_extensions` |
| `GET /api/preview?url=<encoded_file_url>&name=<filename>[&inner=<path_inside_zip>]` | Bounded preview of one record file, or of one file stored inside a remote ZIP (400 for any host outside `zenodo.org` / `infoscience.epfl.ch`, 404 for an unknown archive member, 413 when a member exceeds the in-memory budget, 502 when the repository cannot be reached) |
| `GET /api/record-files?id=<canonical_id>` | Resolves the file inventory of a record stored without preview `entries`, caches it in SQLite + JSON mirror, and returns `{"canonical_id", "file_summary"}` (404 for a non-Zenodo record, 502 when Zenodo cannot be reached) |
| `GET /api/harvest?from=YYYY-MM-DD&to=YYYY-MM-DD&type=dataset` | Runs one live harvest (409 when a harvest is already running, 400 on bad input) |
| `GET /api/logs?since=<cursor>` | Incremental console entries plus the new cursor |
| `GET /api/status` | Version, record count, last run, database and mirror paths |
| `GET /api/filters` | Resource taxonomy plus `preview_extensions` (the sorted `PREVIEW_REGISTRY` keys) for the UI |

---

## 7. In-browser data preview ("surcouche")

Every card whose record reports files carries a **Preview Data** badge in its footer.
It opens a modal overlay that inspects one file at a time without downloading the
record: the overlay has a sticky header with the record title, a file selector (when
the record lists several files), the file-size badge, a direct download link, and it
closes with the button, `Escape` or a click on the backdrop. The whole overlay lives in
`frontend/preview.js` (loaded before `app.js`, still plain ES2017 with no build step),
so `app.js` only keeps the dashboard: cards, filters, exports and polling.

`GET /api/preview` only reads a hard byte budget per format:

| File | Preview |
|---|---|
| `.csv`, `.tsv` | First **256 KB**, decoded UTF-8 (latin-1 fallback), delimiter auto-detected, header row + at most **100 rows** — exactly 100 rows is reported complete and only a real 101st row raises the truncation banner. A first row whose cells all parse as finite numbers is treated as **data**, not as a header: the columns become `Col 1…N` and row 1 stays visible. The overlay renders the **Table / Profile / Chart / Map** views described below |
| `.xlsx` | Up to **4 MB**, parsed with `zipfile` + `xml.etree` only (no spreadsheet library): the **first worksheet** in workbook order, shared strings, inline strings, numbers and booleans, sparse cells kept aligned by their `A1` reference. The worksheet name appears in the banner and the result is the same table payload as CSV, so Profile/Chart/Map work identically — standalone or inside a ZIP |
| `.geojson`, `.json` | First **5 MB**. GeoJSON (`FeatureCollection`, `Feature`, `GeometryCollection`, standard geometries) is rendered on a Leaflet map (loaded lazily from unpkg only when needed, with a formatted-JSON fallback when offline). A `FeatureCollection` keeps its first **2 500 features** and says so in a banner instead of dumping raw JSON; when the file is **larger than 5 MB**, the truncated buffer is still stream-scanned for complete `Feature` objects so the map shows the ones that fit (with a "truncated preview" banner) instead of raw text. Coordinates are transformed to WGS84 with the official Swisstopo formulas for Swiss LV95 (`EPSG:2056`) / LV03 (`EPSG:21781`) metre values — unless the document declares another CRS, in which case nothing is rewritten and a banner names the declared projected CRS (British National Grid `EPSG::27700` shares the LV03 numeric ranges). Other JSON is pretty-printed |
| `.pdf` | Up to **8 MB** are fetched and inlined as base64, then rendered from a Blob URL in an `<iframe>` (the native viewer paginates it; the overlay revokes that URL when you switch file or close the modal). Hot-linking is not an option: Zenodo answers `/content` with `Content-Disposition: attachment`, which would download the file instead of displaying it. A PDF **inside an archive** is extracted locally under the same 8 MB cap; a larger one shows a notice with the download link |
| `.py`, `.js`, `.ts`, `.c`, `.cpp`, `.h`, `.rs`, `.go`, `.java`, `.cs`, `.r`, `.jl`, `.m`, `.groovy`, `.tcl`, `.ijm`, `.sh`, `.sql`, `.toml`, `.ini`, `.cfg`, `.conf`, `.in`, `.xml`, `.rst`, `.tex`, `.bib`, `.cff`, `.rmd`, plus extensionless `Makefile` / `Dockerfile` / `LICENSE` / `README` | Source code, build files and documentation share the text viewer: first **256 KB** in a monospace pane (Markdown files detected by `.md` still get the Rendered \| Raw toggle) |
| `.txt`, `.md`, `.yml`, `.yaml`, `.xyz`, `.cif`, `.pdb`, `.sha256`, `.errors` | First **256 KB**. `.md` files are formatted by default (headings, bold, inline/fenced code, bullet lists, clickable links — every character escaped before formatting) with a **Rendered \| Raw** toggle; other text is a monospace viewer — including crystallographic `.cif`/`.pdb`, `.xyz` trajectories and checksum/error logs |
| `.ipynb` | First **1 MB** of a Jupyter notebook, reassembled as **Markdown** for the existing viewer: Markdown cells verbatim, code cells as fenced blocks labelled with the notebook kernel language, empty cells skipped. The **Rendered \| Raw** toggle applies as for any `.md` file |
| `.zip` | The **central directory only**, read through HTTP `Range` requests (HEAD/Content-Range probe + seekable remote file wrapper), so a 17 GB archive lists its entries with one 1 MB range request. Up to 200 entries: path, extension badge, uncompressed size, and a **Preview** pill on CSV/TSV/XLSX/notebook/JSON/GeoJSON/text/Markdown/YAML/image/TIFF/PDF/source-code members. The banner summarises the extension composition ("180 .csv · 12 .png") and the listing is searchable by path or extension, with a **Previewable only** facet. Clicking a member reads only that file (≤ 10 MB uncompressed, ≤ 12 MB compressed, ≤ 4 MB for inlined images) and shows it under a sticky **← Back to `<archive>` contents** breadcrumb; archives whose directory would exceed a 12 MB metadata budget are refused with HTTP 413 |
| `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tbz2`, `.tar.xz`, `.txz` | TAR has no central directory, so the archive is streamed **once** under a **25 MB** budget and expanded in memory (never written to disk), then listed through the very same table, filter and breadcrumb as a ZIP (up to 200 entries). Members are clickable exactly like ZIP members — a `.csv`, `.xlsx`, `.ipynb`, `.md`, `.py`, `.json`, `.geojson`, `.png`, `.gif`, `.tif` or `.pdf` inside the archive opens in place. Path traversal (`..`, absolute paths, `C:`) is rejected with HTTP 400 and nested archives are never opened. Above 25 MB the overlay explains the real archive size and offers the download link |
| `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.svg` | Hot-linked full-resolution image (images extracted from an archive are inlined as a base64 data URI instead); `.gif` animates natively |
| `.tif`, `.tiff` | Scientific rasters are decoded in **pure Python** (`struct` + `zlib`, no imaging library) up to **12 MB**: uncompressed, Deflate or PackBits strips/tiles, 8-bit or 16-bit, grayscale/RGB/RGBA. 16-bit dynamic range is stretched from `min..max` to `0..255` so dark microscopy and satellite scenes are visible, WhiteIsZero is inverted, and the result is served as a PNG data URI next to a metadata badge bar (dimensions, bit depth, channels, compression, `GeoTIFF, EPSG:2056`). Larger files or unsupported compressions (LZW, JPEG-in-TIFF) still show the extracted TIFF/GeoTIFF header card plus a download link |
| `.mp4`, `.webm`, `.mov` | A native `<video controls preload="metadata">` player: playback streams straight from the repository host, so the video never travels through the harvester. A video stored inside an archive explains that it must be extracted or downloaded |
| `.nc`, `.zarr`, `.gpkg`, `.parquet`, `.h5`, … | Explicit "binary scientific format" notice with the direct download link |
| `.rar`, `.7z`, `.bz2`, `.xz` | No readable member table, so these are never fetched: an explicit "archive format — download to inspect locally" notice with the download link, used for a direct file **and** for such an archive stored inside another one |

**Tabular views.** A `kind: "table"` payload (CSV, TSV or XLSX, standalone or extracted
from an archive) renders through four tabs, each re-rendered from the cached payload
with no network call: **Table** (row numbers, row filter, sticky header), **Profile** (a
profile: per-column type — numeric, coordinate, date or text — non-empty and missing
percentages, then
`min · mean · max` or the unique-value count and top values), **Chart** (inline SVG with
no chart library: X/Y column pickers, real numeric X scaling, `Line | Scatter` — Line
only when X is the row order or strictly monotonic — an optional `Log Y` that drops
non-positive values with an explicit notice, and a line that breaks instead of bridging
missing points) and **Map** (offered only when a numeric latitude/longitude column pair
holds at least one plausible point; the rows become GeoJSON points drawn by the same
lazy Leaflet loader). The default file is chosen smartly: the modal opens the file that
says the most about a dataset — a `README.md`, then `.md`, `.geojson`,
`.csv`/`.tsv`/`.xlsx`, `.ipynb`, `.json`, an image or TIFF, a video, a PDF, a ZIP/TAR and
a `.txt`, and only then the first file of the inventory — so a multi-gigabyte archive is
never opened while a `README.md` is available.

**Session cache.** `frontend/preview.js` keeps a bounded `Map` of the last 40 preview
payloads keyed by `url + "::" + inner_path`. Opening a record, switching files,
leaving a ZIP member with the breadcrumb or closing and reopening the modal therefore
re-renders instantly with **zero network requests**; the cache lives only in the page.

**Security.** The endpoint is a strict SSRF allow-list: only `https://` URLs whose
hostname is `zenodo.org` or `infoscience.epfl.ch` are fetched; anything else is
rejected with **HTTP 400** before a socket is opened.

**File inventory.** `file_summary` keeps its original `count`, `total_bytes`,
`total_human` and `extensions` fields and now also stores `entries` (first **25**
files per record) with `key`, `size`, `size_human`, `ext` and `url`, where `url` is
`files[].links.self` (or the rebuilt
`https://zenodo.org/api/records/<record_id>/files/<key>/content` fallback).
`file_summary` is a tracked field, so a changed upload list marks the row `updated`.
Records harvested before this feature only know the file count: the overlay calls
`GET /api/record-files?id=<canonical_id>`, which fetches
`https://zenodo.org/api/records/<record_id>` once, caches the rebuilt inventory in
SQLite and `data/dataset_cache.json`, and returns it — the file selector is then
populated without re-running a harvest, and later clicks read it straight from
SQLite.

---

## 8. Persistence

| Store | Path | Role |
|---|---|---|
| SQLite | `data/harvester.db` | System of record: one row per canonical id, `first_seen` / `last_seen` / `sync_status`. `harvest_runs` keeps the newest 25 executions and coalesces repeated zero-change runs |
| JSON mirror | `data/dataset_cache.json` | Human-readable snapshot of the last harvest (atomic replace) |

Both paths can be overridden with `HARVESTER_DB` and `HARVESTER_JSON_MIRROR`.
Deleting `data/` resets the application to an empty state without touching configuration;
`data/` is git-ignored, so a checkout never ships a local database or cache file.

The packaged desktop app keeps the same two file names but resolves the folder itself
(`%USERPROFILE%\.enac-it4r-harvester\data`, `~/.enac-it4r-harvester/data`, or the portable
`data/` next to the executable) — see section 5.

---

## 9. Verified upstream constraints

The numbers below were measured against the live APIs during Phase 1 and are enforced in
`backend/config.py`; section 4 of `docs/TECHNICAL_ARCHITECTURE.md` explains each one.

| | Zenodo (InvenioRDM) | Infoscience (DSpace 7) |
|---|---|---|
| Page index | 1-based (`page=0` → HTTP 400) | 0-based |
| Page size | **25** anonymous hard cap | **100** (`size>100` silently skips records) |
| Pacing | 2 s between pages; pause 15 s when `X-RateLimit-Remaining <= 3` | 6.5 s between calls; fail fast on HTTP 429 (`Retry-After: 900`) |
| Throttling | HTTP 429 → honour `Retry-After` and retry the **same page** (3 attempts), so no record is dropped | HTTP 429 → circuit breaker, pages already fetched are kept and the window is reported `rate_limited` |
| Pagination ceiling | **none** — the cursor follows `links.next` to the last page | **none** — the walk ends on `totalPages` / an empty page |
| Hit window | `hits.total > 10 000` splits the date window in two automatically (InvenioRDM's deep-pagination limit) | — |
| Safety valves | AWS WAF challenge replayed through `curl.exe`; 60 s per-request timeout | AWS WAF challenge replayed through `curl.exe`; 60 s per-request timeout |

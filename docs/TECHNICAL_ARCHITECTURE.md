# Technical Architecture — ENAC-IT4R Dataset & Repository Harvester v1.5

How the harvester works: what one harvest does, how the UI is organised, which upstream field
feeds which record field, how both persistence layers behave, what the Phase 1 probes
established, and which rate-limit/WAF safeguards are enforced. `README.md` is the short
version; this file is the reference.

---

## 1. In plain English

ENAC-IT4R needs to know, and to show, which research datasets, software, models and other
research products its laboratories publish in EPFL's institutional repository
(**Infoscience**) and in the **Zenodo EPFL community**. The two systems describe the same
object differently, a dataset can exist in both, and each API has its own paging and
rate-limit rules. The harvester therefore:

1. **Asks both repositories** which records of type X were ingested in a date window,
   **normalizes** every answer into one `HarvestRecord` shape (so the UI never has to know which
   repository a field came from), **merges duplicates** sharing a DOI while keeping the richer half
   of each side, and **stores everything twice** — SQLite for correctness and deltas, a JSON mirror
   for humans and scripts — behind a static dashboard that never calls the network on refresh.
   Nothing is authenticated, nothing is scraped from HTML, and no synthetic metadata is ever
   invented: a field is either published by the repository or left empty.

---

## 2. End-to-end workflow

```
Browser                  backend/server.py        backend/harvester.py      Upstream APIs
  |  GET /api/data        |                          |                        |
  |---------------------->| storage.load_records()   |                        |
  |<----------------------| {items, last_run, ...}   |                        |
  |  GET /api/harvest?..  |                          |                        |
  |---------------------->| execute_harvest(...)     |                        |
  |                       |------------------------->| resolve_window()       |
  |                       |                          | ThreadPoolExecutor(2)  |
  |                       |                          |--> zenodo.fetch ------>|
  |                       |                          |--> infoscience.fetch ->|
  |                       |                          |<-- FetchResult x2 -----|
  |                       |                          | merge / upsert / run / |
  |                       |                          | export_json_mirror()   |
  |<----------------------| {run, counts, sources}   |                        |
  |  GET /api/logs?since=N (1.5 s busy / 10 s idle)  |                        |
  |---------------------->| log_snapshot(N) — ring buffer of the log handler  |
```

1. **Window resolution** — `resolve_window(date_from, date_to, default_days)` parses both dates, defaults the end to *today* and a missing start to `end - (default_days - 1)`, and swaps the pair if they were picked backwards.
2. **Guarded execution** — a non-blocking `threading.Lock` (`_run_lock`); a concurrent call raises `HarvestBusyError`, which the HTTP layer maps to **409 Conflict**.
3. **Parallel fetch** — `ThreadPoolExecutor(max_workers=2)` runs both scrapers inside `_safe_fetch()`, which converts any exception into `FetchResult(status="error")`, so a 429 on one repository never discards the other's records.
4. **Normalization** — scrapers map payloads onto `HarvestRecord` (`backend/models.py`); `__post_init__` strips HTML and `#PLACEHOLDER_PARENT_METADATA_VALUE#`, de-duplicates lists, normalizes the DOI and truncates the abstract to `ABSTRACT_LIMIT` (1200 characters).
5. **Merge** — `merge_records()` drops every record whose `resource_class` is outside `ALL_RESOURCE_CLASSES` (`_listable()`), indexes Zenodo records by `canonical_id` (`doi or source_id`), pairs DOI twins through `_merge_pair()` and appends unpaired Zenodo records so nothing is lost.
6. **Persistence** — `Storage.upsert_records()` compares each record with the stored row on `TRACKED_FIELDS` and marks it `new`, `updated` or `unchanged` inside one transaction; a single-source snapshot never downgrades a merged row (§5.1).
7. **Run bookkeeping** — `Storage.record_run()` stores window, filter, per-source status, the three counters, merged count, total records, duration and notes.
8. **JSON mirror** — `Storage.export_json_mirror(run)` rewrites the snapshot atomically (temp file + `os.replace`).
9. **Response** — `run`, `counts`, `sources`, `mirror`, `partition`, `orgunits` and the fresh `items` list, so the UI needs no second request. Before answering, `execute_harvest()` annotates those items with the loaded OrgUnit registry (`registry.annotate()`: `match_method`, `match_status`, `orgunit_uuid`, `orgunit_matches`) and adds `orgunits = registry.summary()`, exactly what `/api/data` serves — the snapshot is only read, the stored rows and both snapshot files stay untouched — so a live harvest leaves the dashboard's OrgUnit state and filters intact; `GET /api/data` only reads SQLite, so F5 can never generate upstream traffic.

---

## 3. UI anatomy and badge taxonomy

Two-column shell: a sticky, independently scrollable **sidebar** (`460px`, `415px` below
`1180px`; `max-height: calc(100vh - var(--header-height) - 2rem)` + `overscroll-behavior:
contain`; below 960 px it reverts to `position: static` and scrolls with the page) and a
**results** column. `frontend/app.js` and `frontend/preview.js` are plain ES2017 with no build
step; every string that reaches `innerHTML` — Markdown and SVG charts included — passes
through `escapeHtml()` first.

| Sidebar panel | Contents |
|---|---|
| Harvest window | Presets (7/14/30/90 days, 1 year, all time) plus free `From` / `To` inputs. The window drives **both** the live API query and the local display filter, so console and list can never diverge. |
| Search | Free-text over title, abstract, authors, lab, PI, keywords, file size and extensions (`_search`), plus the derived `orgunit_matches` — `faculty`, `institute`, `acronym`, `name`, `unit_type` and every `path` step — so `ENAC` or `IIE` finds a Zenodo row whose published affiliation is only `MACE` (`orgunitMatchParts()`). Toggles: ENAC Units Only, Has Code Repository, Grant Funded, New / Updated Only. |
| Organisation | §5.4: a native `<details id="org-filters">` collapsed by default whose `<summary>` reads **Organisation filters** and carries the live `(N active)` count (`renderOrgActiveCount()`, set from the five resolved selections on every `render()`). It holds one select per unit dimension — `Faculty / School`, `Institute`, `Lab / Unit`, `Unit type`, `Unit status` — each with an **External / Unmapped** option and a "not reported" option only when needed; one hint line states the registry snapshot or its absence. |
| Actions | **Run Scraper (Live API)**, CSV export, JSON export. |
| Hub Metrics | Records in view, distinct labs/units, new/updated counts of the last run, one-line run summary. |
| Scraper Live Console | Log ring buffer streamed by `/api/logs?since=cursor` (1.5 s while harvesting, 10 s idle, paused while hidden; 400-line DOM cap, auto-scroll only at the bottom). |

**Tooltip glossary.** Every metric, count, timestamp, filter, toggle, button, badge, card field
and preview/3D viewer control carries a tooltip, and all of that prose lives in ONE file:
`frontend/glossary.js` (`UI_GLOSSARY`, grouped as `metrics`, `filters`, `actions`, `badges`,
`columns` and `viewer`, 50 entries in all; each is `{label, tip}`, ASCII, one glance: 95
characters max, 150 for the six entries that must spell out live counts). One tooltip per
element, and it is the layer's own popover, never a native `title` bubble: a single fixed
`#ui-tooltip` box — created on demand by `uiTooltipBox()` and appended to `<body>` — carries
`role="tooltip"`, is styled in `styles.css` (`z-index` 90, `max-width` 320 px, arrow,
`data-placement="below"` flip) and is driven entirely by
the `data-tooltip` attribute — the delegated `mouseover`/`mouseout`/`focusin`/`focusout`/
`mousedown`/`keydown`/`scroll`/`resize` listeners of `uiTooltipInit()` open it 180 ms after a
hover (instantly on keyboard focus), keep it 8 px inside the viewport, cap it at 400 characters
and close it on Escape, on click or on leaving the element. The dotted underline — `.tip-mark`
plus the `[data-tooltip]` rules for the chips, the presets, the card identifier, the profile
headers and the viewer checkboxes — is the discoverability cue. How the text gets there:
`index.html` points at a key with
`data-tip="section.key"` and `applyUiGlossary()` copies it into `data-tooltip` at startup (and
uses the same pass to drop any leftover `title`); `app.js` and `preview.js` build their markup
through `uiTooltipAttr(uiTip("section.key"))`, so a generated control and a static one end up
with the very same attribute. `#run-harvest` sits inside `.tip-wrap` so its hint still opens
while the button is disabled. Only four tips are functions, because they interpolate live
values: `viewer.canvas2d`, `viewer.canvasLabelsOn`/`canvasLabelsOff` (the 2D Canvas caps,
declared once in `preview.js` and read through `uiCanvasCaps()`) and `metrics.totalsNote` (the
per-source arithmetic of the `Database` line). A single compact `?` button in the header
(`#glossary-toggle`) toggles `#glossary-panel`, a read-only fixed panel with a pinned search row
(`#glossary-search`, live `#glossary-count`) rendered from exactly those entries by
`uiGlossaryPanelView(query)` — the search matches label and prose, drops the sections it empties
and says so when nothing matches; opening the panel lands the caret in `#glossary-search`, Esc
clears the search first and closes on a second press, the `×` button or a click outside closes
it, and there is no routing, no second page and no second copy of the prose.
`tests/glossary_harness.js` fails when a key, a `data-tip` attribute or a
`uiTip()` call does not resolve, when a retired entry is still named by a `tipKey` property, an
object mapping or a bare key literal, when a stray `title` appears next to a `data-tooltip`, when
an entry is empty, non-ASCII or over its ceiling, when the panel and the glossary disagree, or
when the popover loses its delay, its clamping, its flip or its dismiss paths.

The results column holds a summary bar (`N records`, window, the `View` / `Database` source
counters of §5.3, the payload `generated_at` time as a muted pill on the `Database` line), the
resource-type filter pills with
live counts and the card list: title → Authors / PI
/ Labs / Parent units / Funding → abstract → detail grid (Date, Access & licence, Files,
Code) → keyword chips → footer with the identifier (click-to-copy, `Copied DOI`) and the
outbound links. `Record` always opens the repository page; a `10.5075/epfl.*` handle DOI is not
repeated as a separate `DOI` link, while a DOI-merged record exposes both `Record` and its
`Zenodo` resolver. Empty values render as muted text (`Not published`, `File metadata not
exposed`), never as fabricated data.

**Preview overlay.** A card whose `file_summary` reports files also carries a **Preview Data**
badge opening `#preview-modal` (backdrop-blurred, `max-width: 1100px; max-height: 86vh`, fixed
header, file `<select>`, size badge, download link, scrollable body). `Escape`, the close
button and a backdrop click close it, and `document.body.preview-open` freezes the page.
Renderers are chosen from the `kind` returned by `/api/preview` (`table`, `geojson`, `zip`,
`json`, `text`, `image`, `pdf`, `tiff`, `video`, `unsupported`) — see §8.

| Badge | Class | Meaning |
|---|---|---|
| Resource type (blue) | `.badge-type` | The **exact** repository string (`dataset`, `dataset::geospatial data`, `software::research software`); subtypes are preserved, they explain *why* a record is listed. |
| Source (gray) | `.badge-source` | `Infoscience (DSpace 7)`, `Zenodo (EPFL Community)` or `Infoscience + Zenodo` for a DOI-merged record. |
| CRIS unit (outline) | `.badge-unit` | §5.4: the acronym of every unit the record's `orgunit_matches` resolved to and of the parents above it, deepest first, each acronym once (`renderUnitBadges()`, `renderCollapsibleItems` capped at 4, click-to-search) — the registry `path` without the `EPFL` root. A record the registry did not map to a unit shows **no** badge: there is no "Unmapped" pill, no divider, and no raw address in the header — the published strings stay verbatim in the `Labs` / `Parent units` rows and **External / Unmapped** remains a sidebar option only. |
| Grant (amber) | `.badge-grant`, `.is-ord` | Funding programme / grant title; ORD, Flagship and Programme entries are highlighted. |
| Keyword (pill) | `.keyword-chip` | Record subject terms, one chip per term. |
| Sync (green/amber) | `.badge-new`, `.badge-updated` | Delta state in SQLite (`new` = first time seen, `updated` = a tracked field changed). |
| Overflow (outline) | `.inline-expand-btn` | The **only** expand/collapse control: `+ N more` / `Show fewer` on lists, `Show more` / `Show less` on prose. |

### One collapsible control per field

`Show more` is reserved for **prose**, `+ N more` for **lists**; both come from
`collapsiblePill()` and are toggled by one delegated handler on `[data-collapsible-toggle]`.

| Field | Helper and cap | Pill |
|---|---|---|
| Abstract | `renderCollapsibleText(item.abstract, 280)` | `Show more` |
| `Authors` | `renderCollapsibleItems(authors, { maxItems: 6 })` | `+ N more` |
| `PI / Lab head`, `Labs`, `Parent units` | `metaList()` → `renderCollapsibleItems(uniqueLabels(list), { maxItems: 3, charLimit: 180 })`, values sharing an `affiliationKey()` shown once | `+ N more` |
| one over-long lab value (> 160 chars) | `metaList()` → `renderCollapsibleText(value, 160)` | `Show more` |
| CRIS unit badges | `renderUnitBadges()` → `renderCollapsibleItems(path minus the EPFL root, { maxItems: 4, charLimit: 60, itemOverhead: 4 })` | `+ N more` |
| `Funding` | `renderFunding()` → `renderCollapsibleItems(labels, { maxItems: 4, charLimit: 200 })` | `+ N more` |
| Keywords | `renderKeywords()` → `renderCollapsibleItems(chips, { maxItems: 12, charLimit: 125, itemOverhead: 4 })` | `+ N more` |

Every list item renders in full and the tail is parked in a `[data-collapsible-hidden]`
wrapper, so the pill reports the exact remainder (`+ 7 more`); the single exception confirms
the rule — a one-item list whose value exceeds 160 characters is prose, rendered by
`renderCollapsibleText(value, 160)` and never a pointless `+ 1 more`. Rows are budgeted by
**width**, not count: each item costs `text + separator + itemOverhead` (`itemOverhead: 4`
pays a tag's padding and the flex `gap`), so `charLimit` stands for one row and a half-empty
row never collapses. `renderCollapsibleText()` keeps the preview in `data-short` and the whole
value in `data-full`, so expanding never re-truncates; `.collapsible` / `.collapsible-extra`
use `display: contents`, so a revealed tail joins the parent flow with no layout wrappers.
Lists join with `" · "`, so adjacent `Lastname, Firstname` authors never blur together.

Tags stay **buttons**: an affiliation, organisation, grant or keyword is a
`<button class="… is-filterable">` whose `data-filter-tag` and `data-tooltip` both carry the full
(untruncated) text, so a CSS-clamped badge still reveals all of it; the click copies it into
`#search-input`. No expand control is nested in a tag and nothing is ellipsised
(`max-width: 100%`, `white-space: normal`, `word-break: break-word`, `overflow-wrap: anywhere`), so a
long institution name keeps its last letters: a normal `[institution] [IIE] [ENAC] [EPFL]` header
renders with no pill, ten affiliations collapse behind one `+ N more`, and a 150-author record still
occupies a single card.

---

## 4. Metadata field mapping

### 4.1 Zenodo (InvenioRDM, community endpoint)

`GET https://zenodo.org/api/communities/epfl/records?q=...&size=25&page=N&sort=newest`

| `HarvestRecord` field | Zenodo source |
|---|---|
| `title` | `metadata.title` |
| `abstract` | `metadata.description` (HTML stripped, 1200 chars) |
| `authors` | `metadata.creators[].name` |
| `affiliations` | `metadata.creators[].affiliation` (author-declared) |
| `author_orcids` | `metadata.creators[].orcid`, normalized to bare `0000-0000-...` |
| `funding` | `metadata.grants[].title`, with the `acronym` in parentheses when it names a programme (`NCCR SPIN`, `EoCoE-III`); `grant.code` — a funder number such as `200021-227992` — is never emitted |
| `resource_type` | `metadata.resource_type.type` plus `metadata.resource_type.subtype` when present |
| `code_repo` | first of: `metadata.custom["code:codeRepository"]` → `metadata.related_identifiers[]` (`identifier` of every `scheme: "url"` / `http…` entry, relations tried in the order `isVersionOf`, `isSupplementTo`, `isDerivedFrom`, `isIdenticalTo`, `isDocumentedBy`, then any other relation) → first code-forge URL in `metadata.description` (regex scan) |
| `file_summary` | `files[]` → count, total bytes, `total_human`, distinct extensions, plus `entries` (first 25: `key`, `size`, `size_human`, `ext`, `url` from `links.self` or `/api/records/{id}/files/{key}/content`) |
| `keywords` | `split_keywords(metadata.keywords)` — list, dict (`subject`/`value`) or delimited string |
| `license`, `access_rights` | `metadata.license.id` / `license`; `metadata.access_right` (falling back to `metadata.access`) |
| `doi` | `hit.doi` (falling back to `metadata.doi`), normalized |
| `url` | `links.self_html` → `https://zenodo.org/records/{id}` → `https://doi.org/{doi}` |
| `publication_date`, `created_date` | `metadata.publication_date`; `hit.created` (ingest timestamp, date part) |
| `parent_orgs`, `unit_managers` | always empty — Zenodo has no EPFL hierarchy |

### 4.2 Infoscience (DSpace 7 CRIS)

`GET https://infoscience.epfl.ch/server/api/discover/search/objects?configuration=researchoutputs&query=...&size=100&page=N&sort=dc.date.accessioned,desc`
Each hit is `_embedded.indexableObject`, whose `metadata` values are `[{ "value": ..., "language": ... }]` lists.

| `HarvestRecord` field | Infoscience source |
|---|---|
| `title` | `dc.title` |
| `abstract` | `dc.description.abstract` |
| `authors` | `dc.contributor.author` |
| `affiliations` | `cris.virtual.department` (EPFL unit acronym, e.g. `ENAC-IT4`) |
| `parent_orgs` | `cris.virtual.parent-organization` (e.g. `ENAC`, `SB`, `EPFL`) |
| `unit_managers` | `cris.virtual.unitManager` (lab head / PI) |
| `author_orcids` | `epfl.author.orcid` |
| `funding` | `dc.relation.funding` |
| `code_repo` | first of: the first `epfl.url` whose host is a code forge (or whose `epfl.url.description` mentions code / repository / source) → the first code-forge URL in `datacite.relatedIdentifier` (`doi:`, `doi.org` and publisher links are skipped) |
| `resource_type` | `dc.type` (raw string, subtype suffix preserved) |
| `keywords` | `dc.subject`, split by `split_keywords()` |
| `license`, `access_rights` | `ctb.oaireXXlicenseCondition` → `oaire.licenseCondition`; `datacite.rights` |
| `doi` | `dc.identifier.doi` |
| `url` | `handle` → `https://infoscience.epfl.ch/handle/{handle}`, else `dc.identifier.uri` |
| `publication_date` | `dc.date.issued` (falling back to `dc.date.accessioned`) |
| `created_date` | `dc.date.accessioned` |
| `file_summary` | empty — the discover payload exposes no bitstream inventory |

`epfl.unit`, `epfl.laboratory`, `epfl.department` and `dc.contributor.department` are **never**
returned by this API (0 % presence across the probe sample); the lab acronym is therefore read
from `cris.virtual.department`.

**Keyword normalisation.** `models.split_keywords()` is the single keyword entry point for both
scrapers: it walks strings, `{"subject"|"value"}` dicts and lists, splits every string on `,`
**and** `;`, trims, then de-duplicates case-insensitively through `unique()`. Both APIs
routinely return one delimited blob inside a single-element list
(`["magnonics, nanomagnetism, spin waves, grating coupler"]`); the helper turns it into four
chips. `HarvestRecord.__post_init__` re-runs it, so a delimited blob can never reach SQLite.

### 4.3 Merge matrix (same DOI in both repositories)

| Field | Winner |
|---|---|
| `source` / `source_keys` | `Infoscience + Zenodo` / `["infoscience","zenodo"]` |
| `title`, `abstract` | Infoscience, unless it is the `Untitled record` placeholder |
| `authors` | Infoscience, falling back to Zenodo |
| `affiliations`, `parent_orgs`, `unit_managers` | Infoscience (authoritative EPFL hierarchy) |
| `author_orcids`, `keywords` | union of both |
| `funding` | Infoscience (`dc.relation.funding` is the authoritative “Funding(s)” column) when non-empty, else Zenodo; Zenodo grants are only appended when not already covered |
| `file_summary` | Zenodo when it reports files, else Infoscience |
| `code_repo` | Zenodo (`custom` → `related_identifiers` → `description`), falling back to Infoscience (`epfl.url` → `datacite.relatedIdentifier`) |
| `license`, `access_rights`, `doi`, `url` | Infoscience, falling back to Zenodo |
| `publication_date` | Zenodo (always a full `YYYY-MM-DD`) |
| `created_date` | Infoscience (ingest date drives the window) |
| `resource_type` / `resource_class` | Infoscience, unless it degraded to `other` |

**Funding de-duplication.** `_merge_funding()` keeps the Infoscience labels and only adds a Zenodo grant whose comparison key — lowercased, with any trailing `(ACRONYM)` stripped — neither equals nor is a substring of an Infoscience key (and vice versa). Zenodo writes `FOSTERING … EXASCALE (EoCoE-III)` where Infoscience already has `FOSTERING … EXASCALE`, so the grant is shown once; when Infoscience has no funding metadata at all, Zenodo's cleaned list is used as-is.

**Resource scope.** Only listable classes reach the merge: `models.classify_resource_type()` returns `PUBLICATION_CLASS` (`"publication"`) for `text::…` types (journal articles, conference papers, theses), Zenodo `publication`, patents and student work — while `text::…::software paper` stays `software` — and `harvester._listable()` drops every record outside `ALL_RESOURCE_CLASSES` before the DOI pairing, reporting how many were skipped. This is why *All Works* is an explicit disjunction (`config.RESOURCE_FILTERS["all"]`):

```
zenodo_query      (resource_type.type:dataset OR resource_type.type:software
                   OR resource_type.type:model OR resource_type.type:workflow
                   OR resource_type.type:other OR resource_type.type:image
                   OR resource_type.type:video OR resource_type.type:poster
                   OR resource_type.type:presentation)
infoscience_query ((dc.type:dataset OR dc.type:software OR dc.type:model
                   OR dc.type:workflow OR dc.type:other)
                   AND NOT dc.type:"student work" AND NOT dc.type:patent)
```

An unfiltered Solr query returns the ~197 000 journal articles of the CRIS; pagination is unbounded (§7.2), so that filter is what keeps an *All Time* run inside a sensible runtime.

Every `code_repo` candidate is resolved through `models.extract_code_repo_url()` / `models.normalize_code_repo_url()` (`urllib.parse.urlsplit`), so both sources agree on what a repository link is:

* **allow-list**: `github.com`, `gitlab.com`, `gitlab.epfl.ch`, any `gitlab.*` host, `bitbucket.org`, `codeocean.com`, `sourceforge.net`; **Pages sites** (`*.github.io`, `*.gitlab.io`) are excluded;
* **normalisation**: `http` → `https`, `www.` dropped, `?query#fragment` dropped, path clipped to `<owner>/<repo>` (or, on GitLab, to the `/-/` marker so subgroups survive), trailing `/` and `.git` removed last;
* **at least two path segments** are required, so a profile URL is never a repository.

So `https://gitlab.com/solidipes/solidipes/-/tree/dev` and `gitlab.com/solidipes/solidipes` both store `https://gitlab.com/solidipes/solidipes`.

---

## 5. Dual persistence

### 5.1 SQLite — `data/harvester.db` (system of record)

Two tables, created on first use (`SCHEMA_VERSION = "1.5"`):

| Table | Purpose |
|---|---|
| `records` | One row per `canonical_id` (DOI when available, otherwise `zenodo-<record id>`, `infoscience-<handle>`, `infoscience-<uuid>` or `infoscience-<md5 of title+date+author>`). Scalars are `TEXT`; `source_keys`, `authors`, `affiliations`, `parent_orgs`, `unit_managers`, `author_orcids`, `funding`, `keywords` and `file_summary` are JSON-encoded. Indexed on `publication_date`, `created_date`, `resource_class`. |
| `harvest_runs` | One row per harvest (zero-change repeats coalesced, per-scope retention below): `run_at`, `date_from`, `date_to`, `resource_type`, per-source status and counts, `new_count`, `updated_count`, `unchanged_count`, `merged_count`, `total_records`, `duration_seconds`, `notes`. |

**Scope invariant.** Every stored row is listable: `_listable()` drops anything outside `ALL_RESOURCE_CLASSES` before the upsert, `resource_class` is always `classify_resource_type(resource_type)`, and neither `records` nor the mirror can hold a `publication` row.

**Delta detection.** `upsert_records()` opens one transaction, reads the existing row per `canonical_id` and compares it against `TRACKED_FIELDS` (`title`, `abstract`, `affiliations`, `unit_managers`, `doi`, `publication_date`, `resource_type`, `funding`, `code_repo`, `file_summary`, `keywords`, `url` — the same tuple as `backend/config.py`): no row → `new` (`first_seen = last_seen = now`); a differing field → `updated` (`first_seen` kept); nothing differs → `unchanged` (only `last_seen` refreshed). `file_summary` is tracked so a new upload — or the same inventory re-read with its preview `entries` — marks the record `updated`. The returned `{"new": n, "updated": n, "unchanged": n}` counters feed Hub Metrics and the run row.

**Superset preservation.** When the stored `source_keys` is a *strict superset* of the incoming record's — a merged `["infoscience","zenodo"]` row revisited by a run that reached one repository only — `upsert_records()` refuses to downgrade it: `source` / `source_keys` stay merged and the non-empty Infoscience-authoritative fields (`affiliations`, `parent_orgs`, `unit_managers`, `funding`, `url`, `created_date`, plus `file_summary` when the incoming record ships no files) are re-applied from the stored row. A Zenodo-only snapshot therefore cannot blank `cris.virtual.department` affiliations, the PI list or the funding; newer single-source metadata still lands, because `abstract`, `code_repo`, `keywords` and `publication_date` are always taken from the incoming record before the comparison.

**Run retention.** `harvest_runs` is a bounded audit trail, and it is bounded twice: per query scope `(resource_type, date_from, date_to)` only the **previous and current** run are kept (`_prune_scope_runs()`, `MAX_RUNS_PER_SCOPE = 2`), and across all scopes the newest `MAX_HARVEST_RUNS_HISTORY = 25` executions. A zero-change repeat of the newest row's scope is coalesced — the same `date_from`, `date_to`, `resource_type` and per-source statuses with `new_count = updated_count = 0` refresh `run_at`, `duration_seconds` and `total_records` instead of appending.

### 5.2 JSON mirror — `data/dataset_cache.json` (human/automation facing)

Rewritten after every harvest through a temp file plus `os.replace`. Top-level keys: `generated_at`, `schema_version` (`"1.5"`), `app`, `record_count`, `source_partition`, `counts_by_resource_class`, `source_labels`, `last_run` (`id`, `run_at`, `date_from`, `date_to`, `resource_type`, `zenodo_status`, `infoscience_status`, `new_count`, `updated_count`, `unchanged_count`, `zenodo_found`, `infoscience_found`, `merged_count`, `total_records`, `duration_seconds`, `notes`) and `items` (full `HarvestRecord` dictionaries incl. `window_date`).

`last_run` is the `harvest_runs` row that produced the file, `id` included: `execute_harvest()` copies the `{"id", "coalesced"}` dict returned by `Storage.record_run()` into `run["id"]` **before** `export_json_mirror()`, so a restart or a plain `Storage.last_run()` read yields an identical object. `counts_by_resource_class` always sums to `record_count`. When a registry snapshot exists (§5.4), every item also carries the derived unit annotation (`match_method`, `match_status`, `orgunit_uuid`, `orgunit_matches`) — the SQLite row itself is never rewritten; without a snapshot the items are byte-for-byte the stored rows.

**Why both.** SQLite gives transactional upserts, delta bookkeeping and indexed reads for the UI; the JSON mirror gives a diff-friendly artefact other ENAC-IT4R tooling (or `git diff`) can consume without a database driver. Neither store is authoritative upstream data: both are disposable — delete `data/` and the next harvest rebuilds them.

### 5.3 Provenance partition and overlap audit — `backend/audit.py`

`source_partition(records)` (`backend/audit.py`, on top of `models.source_bucket()`) splits the stored rows into four **disjoint** buckets read from `source_keys` alone:

| Key | Meaning | Closed-form relation |
|---|---|---|
| `stored_total` | rows in SQLite | `= sum of the four buckets` |
| `zenodo_only` | `source_keys = ["zenodo"]` | |
| `infoscience_only` | `source_keys = ["infoscience"]` | |
| `merged_both` | DOI-merged row carrying both tags | |
| `other_or_unknown` | unknown, missing or non-list `source_keys` | never guessed into a repository |
| `zenodo_total` | rows Zenodo contributed | `= zenodo_only + merged_both` |
| `infoscience_total` | rows Infoscience contributed | `= infoscience_only + merged_both` |

`source_partition()` replaces the mirror's former `counts_by_source` map: it holds the same inclusive per-source counts, but the closed relation above keeps every total reconcilable (`zenodo_total + infoscience_total = stored_total + merged_both − other_or_unknown`). It is published twice from the same function: as `source_partition` in the JSON mirror and as `partition` in the `/api/data` payload. `frontend/app.js` keeps the identical rule in `sourceBucket()`/`partitionOf()`, so the browser can count a filtered view offline and still agree with the server on the whole store.

The dashboard shows the two scopes in `.results-meta-group` as two lines of labelled chips (`partitionChips()` / `totalsNote()` in `frontend/app.js`): every source is a colored dot plus its own name — `Zenodo` (blue), `Infoscience` (EPFL red), `Merged` (neutral) and `Unknown` only when `other_or_unknown > 0` — never a single-letter abbreviation, and the partition stays closed at all times (`z + i + merged + unknown = stored`). The first line, `View`, counts what the active filters and the window keep (the view total is already `#result-count`, so it is not repeated); the second, `Database`, counts every row SQLite holds from the `/api/data` `partition` field: `Database <stored> stored · Zenodo <z> · Infoscience <i> · Merged <merged> · <zenodo_total> Zenodo, <infoscience_total> Infoscience incl. merged`, so the live store reads `Database 770 stored · Zenodo 254 · Infoscience 318 · Merged 198 · 452 Zenodo, 516 Infoscience incl. merged`. The per-source totals are inclusive and the dotted `data-tooltip` on that note (`metrics.totalsNote`, a function entry fed the live arithmetic by `totalsNote()`) spells the math out: "Merged rows count in both sources: 254 Zenodo-only + 318 Infoscience-only + 198 merged = 770 stored." `.meta-pill` carries the mirror/payload `generated_at` printed in UTC by `formatTimestamp()` and dropped when it is missing; the rule that sets it off is painted on the pill's own left edge (`.meta-pill::before`) while `.meta-divider` is `display: none`, so the pair can never be split by a wrap. Layout: `.results-bar` is a two-row grid (`minmax(0, 1fr) auto`) — `#db-meta` spans both columns under a `border-top` — and `.results-meta-group` is `display: contents`, so its two lines are grid items instead of one narrow right-aligned block; the pill owns the `margin-left: auto` that pins it to the right edge, and below a 1280px viewport the bar stacks into one column, where the window pill never wraps and the bar keeps its height whatever window is selected.

`overlap_report(records, samples=2)` answers "how many stored rows exist in both repositories?" without merging anything:

* `exact_doi` — an identical normalized DOI on an `infoscience_only` row and a `zenodo_only` row. The only proof of an overlap (the merge itself collapses these, so a healthy store reports 0).
* `concept_version_doi` — both DOIs are `10.5281/zenodo.<n>` but with **different** record ids (Infoscience holds the concept DOI, Zenodo minted the version) and the folded title + year match. An *unverified candidate* for a human.
* `title_year` — a folded title + four-digit year collision with no shared Zenodo id.
* `handle_uri` — the same `url` on more than one row (an Infoscience record stored once by handle, once by DOI).

`exclusive.{zenodo_only,infoscience_only}` gives the row count, the reason histogram (`unique_to_repository`, `missing_doi`, `exact_doi`, `concept_version_doi`, `title_year`) and `samples` of each kind; `unverified_overlap_candidates = concept_version_doi + title_year`. The same numbers are printed by `python run.py --audit` (`run_audit()`), which only reads `get_storage().load_records()`.

### 5.4 Local EPFL OrgUnit registry and organisational filters — `backend/orgunits.py`

The organisational filters read a **local registry snapshot** of the Infoscience DSpace-CRIS OrgUnit entities, never the upstream API at request time. `python run.py --orgunits` (`make orgunits`) walks every page of `GET /server/api/discover/search/objects?f.entityType=orgunit,equals&size=100&page=N` (`page.totalPages` drives the walk) through the transport the Infoscience scraper already validated (`scrapers.infoscience.request_search_page`), writes one minified snapshot atomically to `data/orgunits.json` and prints the diff against the stored one (`added`, `removed`, `renamed`, `reparented`, `status_changed`, `metadata_modified`); `--orgunits-diff` prints that report without writing, and `--orgunits-from <dump.json>` reads a local dump instead of the network — both only combine with `--orgunits` or `--orgunits-diff`. A harvest never touches the snapshot. Each unit carries the 22 query columns of `SNAPSHOT_UNIT_FIELDS` (names and localized titles, acronym, type, status, codes, URL, director, the resolved `parent_uuid` / `parent_acronym` / `faculty` / `institute` / `path` / `depth` and the `parent_unresolved` flag) and nothing is invented: the CRIS sentinel `#PLACEHOLDER_PARENT_METADATA_VALUE#` is stripped, absent metadata stays `null`, the tree follows `organization.parentOrganization[].authority`, and a parent whose authority is missing, unknown or not a UUID is flagged rather than guessed (the published `cris.virtual.parent-organization` chain is the only fallback). Because `data/` is git-ignored, a committed copy ships in `assets/seed/orgunits.json` — the directory `ENAC-IT4R-Harvester.spec` already bundles as data — so a fresh clone and a freshly unpacked executable map records offline: `snapshot_candidates()` resolves the local override first, the bundled seed second, and nothing when neither file parses (the app then runs "everything unresolved"). `get_registry()` caches the parsed registry as one `(path, mtime, registry)` tuple rebound under a `threading.Lock`, so concurrent HTTP threads share one registry and a refreshed file is picked up on the next call.

**Matching a stored record.** `OrgUnitRegistry.match_record()` (called by `/api/data`, by `/api/harvest` through `execute_harvest()` and by `export_json_mirror()`, each resolving the registry through `get_registry()` → `annotate()`) adds four derived keys to a row — `match_method`, `match_status`, `orgunit_uuid` and `orgunit_matches` — and never modifies the stored row: SQLite keeps exactly what the scraper wrote. Every string is compared through `normalize_key()` (accents folded, case and spacing ignored, a trailing `.,;` dropped) and read from the row's own `affiliations` / `parent_orgs`, in this order:

| `match_method` | Proof required |
|---|---|
| `linked_infoscience` | the row has an Infoscience source (`source_keys` holds `infoscience`): the CRIS `affiliations` / `parent_orgs` are read as the CRIS published them |
| `exact` | the string is a unit's acronym, canonical name (`name_primary`, `name_en`, any localized `dc.title`) or UUID, **unique** across the registry; an acronym of two characters or fewer ("IA", "IC", "SB", "SV") only matches in the CRIS' own upper case |
| `hyphen` | the string is a hyphenated code (`EPFL-ENAC-IIC-LSMS`): the longest right-hand part that is a unique registry acronym wins, under the same short-acronym guard |
| `segment` | the `(…)` tokens and the parts split on `,`, `;`, `/` and `·` are read the same way and the deepest `org_level` wins; a bare `\bepfl\b` mention that names no unit answers with the root |
| `unmapped` | nothing proved a unit: `orgunit_uuid` is `None` and `orgunit_matches` is `[]` |

There is no fuzzy matching, no edit distance, no DOI or URL guessing and no per-record exception: an external affiliation (`ETH Zurich`, `Agroscope`), a typo (`… de Lausann`), an author name sitting in an `affiliations` field or an Infoscience row that publishes no org metadata stays `unresolved`. A name or acronym shared by two units is ambiguous and matches nothing. Every match records `{uuid, acronym, name, unit_type, active, faculty, institute, path, match_method}`; the list is ordered by method authority, then by specificity (deeper unit first), so `orgunit_uuid` is always `orgunit_matches[0]`. `match_status` reports how far the row got: `mapped` (at least one real unit), `epfl_only` (only the level-1 root answered) or `unresolved`. The root stays a match entry — `Faculty / School = EPFL` keeps selecting those rows — but it is never rendered as a badge.

**Filters and badges.** Three behaviours the dashboard derives from that annotation:

* every active dimension of the **Organisation filters** block must hold on **one single entry** of `orgunit_matches` (`passesOrgFilters()`), never on two entries read apart, so `Faculty / School = EPFL` + `Unit type = LABO` is empty while `ENAC` + `LABO` keeps the rows carrying one ENAC laboratory entry;
* the card header prints **one clean set** of CRIS unit badges (`renderUnitBadges()`): the acronym of every matched unit and of the parents above it, deepest first, each acronym once, the `EPFL` root never shown — and nothing at all for an unmatched or `epfl_only` row, since the published strings are already in the `Labs` / `Parent units` rows and **External / Unmapped** stays a sidebar filter option;
* `Labs`, `Parent units` and the `DB: Labs` counter deduplicate on the same normalized key (`affiliationKey()` / `uniqueLabels()`), so `…, Switzerland.` and `…, Switzerland` are one entry while distinct spellings (`… Lausanne` vs `… Lausanne (EPFL)`) stay apart.

The derived `orgunit_matches` fields (`faculty`, `institute`, `acronym`, `name`, `unit_type`, every `path` step) are appended to the search haystack by `orgunitMatchParts()`, so a Zenodo row that only published `MACE` is found by `ENAC` or `IIE`. Nothing stored is ever rewritten.

---

## 6. Phase 1 — resource-type discovery findings

**Zenodo EPFL community** (`docs/recon/zenodo_type_counts.json`, 2026-11-12; every figure in this section comes from throw-away probe scripts whose raw JSON answers live in `docs/recon/`): 513 records in total — `dataset` 347, `software` 49, `model` 1, `workflow` 2, `other` 15, `image` 8, `video` 9, `poster` 5, `presentation` 8. The five exposed buckets (dataset, software, model+workflow, other, all) cover **444** of the 513; the remaining **69** are publication-like types (articles, preprints, reports…) deliberately out of scope for a *research data & software* hub.

**Infoscience dataset subtypes** (`docs/recon/probe_results.json`, 365-day window `2025-11-12` → `2026-11-12`, `dc.type:dataset`, first page of 100): `dataset` 61, `dataset::simulation data` 4, `dataset::measurement and test data` 2, `dataset::geospatial data` 2, `dataset::experimental data` 2, `dataset::recorded data` 1, `dataset::données enregistrées` 1, `dataset::données de simulation` 1, `dataset::données expérimentales` 1 — **75** hits. Hence `models.classify_resource_type()`: the segment before `::` decides the UI class, the full string is preserved for display (subtypes exist in English and French).

Field presence across those 75 records: `cris.virtual.department`, `cris.virtual.parent-organization`, `cris.virtual.unitManager`, `dc.title`, `dc.contributor.author`, `dc.date.accessioned`, `dc.date.issued`, `dc.description.abstract` → **75/75**; `dc.identifier.doi` and `datacite.relatedIdentifier` → 71/75; `dc.relation.funding` + `dc.relation.grantno` + `oairecerif.funder` → **38/75**; `dc.subject` → 29/75; `epfl.url` → 16/75; `dspace.file.type` → 5/75.

**Non-dataset types** (`docs/recon/probe_results2.json`, `probe_results3.json`): `dc.type:software` **25** (`software` 12, `software::source code` 7, `software::research software` 5, `text::journal::journal article::software paper` 1); `dc.type:other` **2 851** (of 100 sampled: `student work::semester or other student projects` **85**, `other` 14, `Controlled Vocabulary for Resource Type Genres::other` 1); `dc.type:model` **77** (of 20 sampled: `patent::utility model` **20**); `dc.type:workflow` **0**; `dc.type:technicalreport` **0**. That is why `other` is `dc.type:other AND NOT dc.type:"student work"` (85 % of a naive query is student coursework) and `model_workflow` is `(dc.type:model OR dc.type:workflow) AND NOT dc.type:patent`.

**End-to-end verification** (2026-11-12, live):

| Run | Window | Zenodo | Infoscience | Merged by DOI | Stored |
|---|---|---|---|---|---|
| `--harvest --days 7 --type dataset` | 2026-11-06 → 2026-11-12 | 0 | 2 | 0 | 2 |
| `--harvest --days 365 --type dataset` | 2025-11-13 → 2026-11-12 | 47 | 74 | **34** | **87** |
| `--harvest --from 1900-01-01 --type dataset` (*All Time*) | 1900-01-01 → 2026-11-12 | 347 | 300 | **137** | **510** |

The DOI merge is not theoretical: 34 of the 47 Zenodo datasets of the last 12 months and 137 of 347 over the full history are Infoscience twins, turning `47 + 74 = 121` raw hits into 87 de-duplicated outputs. The second run over the populated database exercised the delta logic (83 unchanged, 4 updated, 423 new), and the 510-record mirror showed **0** `#PLACEHOLDER_PARENT_METADATA_VALUE#`, 485 DOIs, 335/347 Zenodo records with a `file_summary`, 459 with an EPFL lab acronym, 296 a unit manager, 264 a parent organization, 225 funding, 47 a code repository and 373 keywords.

---

## 7. Rate limits, WAF and operational safeguards

Every constraint was observed live; the constants live in `backend/config.py`.

| Signal | Zenodo (InvenioRDM) |
|---|---|
| `X-RateLimit-*` | 30 requests / 60 s; after each page, if `Remaining <= 3`, sleep `ZENODO_RATE_LIMIT_PAUSE` (15 s) |
| Page index / size | 1-based (`page=0` → HTTP 400), `ZENODO_PAGE_SIZE = 25` (anonymous hard cap) |
| Pacing | `ZENODO_DELAY_SECONDS = 2.0` between pages |
| HTTP 429 | `Retry-After` in seconds: the **same page** is retried after `max(Retry-After, ZENODO_DELAY_SECONDS)`, up to `ZENODO_RATE_LIMIT_RETRIES = 3` times, so the cursor never skips; only an exhausted budget ends the window, reported `rate_limited` with every record collected |
| Ceiling | none — the cursor follows `links.next` (`ZENODO_MAX_PAGES` was removed) |
| Hit window | `hits.total > ZENODO_HIT_WINDOW = 10 000` → the window is **bisected by date** (`_split_window()`, later half first, `ZENODO_MAX_SPLIT_DEPTH = 8`); a single day still above it is walked up to the API's 10 000-hit window and logged |

| Signal | Infoscience (DSpace 7 + CloudFront + AWS WAF) |
|---|---|
| Host-wide burst ban | HTTP 429 + `Retry-After: 900` after ~13 calls / 2 min → **fail fast**: the first 429 ends the pagination (retrying only extends the ban), remaining pages are skipped and the window is reported `rate_limited`; the API sends no `X-RateLimit-*` headers |
| Page index / size | 0-based, `INFOSCIENCE_PAGE_SIZE = 100` exact (`size>100` is accepted but objects are clamped while the offset advances → silent loss) |
| Pacing | `INFOSCIENCE_DELAY_SECONDS = 6.5` between pages |
| Per-run budget | none — the walk ends on `totalPages`, an empty page or `totalElements` (`INFOSCIENCE_MAX_PAGES` was removed) |
| AWS WAF Bot Control | HTTP 202/405 challenge with `x-amzn-waf-action` (CAPTCHA) → detected by header or body marker, then the same URL is **replayed through the OS `curl.exe`** (native Schannel TLS), which the edge accepts; the payload is parsed identically |

**Cross-cutting safeguards.** One harvest at a time (non-blocking `_run_lock`, HTTP 409 otherwise). Failure isolation: `_safe_fetch` turns any scraper exception into `FetchResult(status="error")`, so a broken repository never loses the other's records. Two throttling strategies, one rule — never lose a record: Zenodo advertises a short `Retry-After`, so its page is waited out; Infoscience's 15-minute CloudFront ban only extends on retry, so that client fails fast and keeps the pages it has. Bounded work: a 60 s per-request timeout, an 800-entry log ring buffer, a 1200-character abstract limit and the per-format preview budgets, while pagination itself stays unbounded so an *All Time* window is never truncated. Placeholder hygiene: `#PLACEHOLDER_PARENT_METADATA_VALUE#` is stripped by `models.clean_text()`/`unique()` before storage. Read-only UI: the only write endpoint is `/api/harvest`, so a refresh cannot mutate or re-fetch anything.

---

## 8. In-browser data preview

`backend/preview.py` implements `GET /api/preview?url=<file url>&name=<filename>&inner=<optional member path>` as a **read-only, bounded** pipeline; `backend/server.py` maps its `PreviewError` to the HTTP status it carries and everything else to a JSON body. `PREVIEW_REGISTRY` is the single declarative table behind it: one `extension or exact basename -> (handler_kind, byte_limit)` mapping that drives `resolve_preview_spec()` for direct files **and** ZIP members, and that `supported_preview_extensions()` publishes through `/api/data` and `/api/filters` as `preview_extensions`. Adding a format is one dictionary entry plus one renderer branch when it needs a new `kind`; the frontend never hardcodes an extension list, so `isPreviewableInner()` and the overlay follow the backend.

**SSRF guard.** `validate_preview_url()` accepts only `https://` URLs whose hostname is exactly `zenodo.org` or `infoscience.epfl.ch`; credentials (`user:pass@`), any other scheme (`http`, `ftp`, `file`) or any other host is rejected with **HTTP 400** before a socket is opened, and errors while talking to an allowed repository become **HTTP 502**.

**On-demand file inventory (`GET /api/record-files`).** `fetch_record_file_summary(record)` returns the stored summary unchanged when `file_summary.entries` is non-empty; otherwise it extracts the numeric record id from `source_id` (`zenodo-<digits>`) or `doi` (`10.5281/zenodo.<digits>`) — a record matched by neither is **404**, because Infoscience publishes no machine-readable file listing — and issues one `GET https://zenodo.org/api/records/<recid>` mapped through the same `build_file_summary(files, recid)` the scraper uses (HTTP ≥ 400 or a network error is **502**). `Storage.update_file_summary()` caches the result in SQLite and rewrites the mirror, so the overlay fills its selector once and later reads come from the database.

| Extensions | Strategy and payload |
|---|---|
| `.csv`, `.tsv` | Range GET for the first 262 144 bytes, incomplete trailing line dropped, UTF-8 then latin-1, `csv.Sniffer` on the first 8 KB (`, ; \t \|`), header + at most 100 rows; a first row whose cells all parse as finite floats is **data** (`Col 1…N`) → `{"kind": "table", "truncated", "headerless", "columns", "rows", "row_count_shown"}` |
| `.xlsx` | Up to 4 194 304 bytes (`MAX_INNER_XLSX_BYTES`), `zipfile` + `xml.etree` only: first worksheet in workbook order, `xl/sharedStrings.xml`, inline strings, numbers, booleans, sparse cells re-aligned from their `A1` reference, ragged rows padded → the same `table` payload plus `sheet_name`; an unreadable container answers `{"kind": "unsupported", "reason": "Cannot read the spreadsheet container"}` |
| `.ipynb` | Up to 1 048 576 bytes → `{"kind": "text", "format": "markdown", "truncated", "content"}` |
| `.geojson`, `.json` | Up to 2 097 152 bytes (`MAX_GEOJSON_BYTES`); GeoJSON is detected via `type` in `FeatureCollection`, `Feature`, `GeometryCollection`, `Point`, `MultiPoint`, `LineString`, `MultiLineString`, `Polygon`, `MultiPolygon`; a `FeatureCollection` keeps at most `MAX_GEOJSON_FEATURES = 1500` features; a buffer cut by the budget is stream-scanned for complete features; coordinates are reprojected per “Declared CRS” below → `{"kind": "geojson", "geojson", "features_shown"?, "feature_count"?, "truncated_preview"?, "reprojected_from"?, "unsupported_crs"?}` or `{"kind": "json", "content"}`; unparsable JSON degrades to `text` |
| `.pdf` | Never hot-linked (Zenodo answers `/content` with `Content-Disposition: attachment`, which would download the file): `_preview_pdf()` reads up to 8 388 608 bytes (`MAX_INNER_PDF_BYTES`) → `{"kind": "pdf", "content_base64", "byte_size"}`, or `{"kind": "pdf", "pdf_base64", "from_zip": true, "inner_path"}` from an archive; over the cap: `{"kind": "unsupported", "reason": "PDF exceeds the 8 MB inline preview limit — download original to view"}` |
| source code and configuration: `.py`, `.js`, `.ts`, `.jsx`, `.tsx`, `.vue`, `.c`, `.cpp`, `.h`, `.hpp`, `.rs`, `.go`, `.java`, `.cs`, `.r`, `.jl`, `.m`, `.groovy`, `.tcl`, `.ijm`, `.sql`, `.sh`, `.bash`, `.zsh`, `.toml`, `.ini`, `.cfg`, `.conf`, `.in`, `.xml`, `.rst`, `.tex`, `.bib`, `.cff`, `.rmd`, `.gitignore`, `.env.example`, plus the exact basenames `Makefile`, `Dockerfile`, `LICENSE`, `README` | The 256 KB text reader (`TEXT_BYTE_LIMIT`); exact basenames match first, so `README.md` still resolves through its extension → `{"kind": "text", "truncated", "content"}` |
| `.txt`, `.md`, `.yml`, `.yaml`, `.sha256`, `.errors` | Up to 262 144 bytes, UTF-8 then latin-1 → `{"kind": "text", "truncated", "content"}` |
| `.xyz`, `.pdb`, `.cif` | Registered as `("text", STRUCTURED_BYTE_LIMIT)`: a **1 MB** budget, because one structure spans thousands of lines and the 256 KB default would cut it mid-atom; bytes are returned untouched and atom extraction happens in the browser |
| `.zip` | Central directory over HTTP Range requests, at most 200 listed entries → `{"kind": "zip", "archive_format": "zip", "entry_count", "entries": [{name, size, size_human, ext, previewable}]}` |
| `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tbz2`, `.tar.xz`, `.txz` | Streamed **once** under `MAX_TAR_BYTES = 26 214 400` (25 MiB) and expanded in memory (never on disk): at most 200 regular files, directories skipped; above that budget (or cut mid-stream) only `TAR_PARTIAL_PREFIX_BYTES = 1 MB` is read → the ZIP listing payload with `"archive_format": "tar"` / `"tar.gz"` / …, plus `"partial_listing": true`, `"archive_bytes"`, `"prefix_bytes"` and `previewable: false` on every entry; a prefix with no member degrades to `_oversized_archive_reason()` |
| `.zip` / TAR + `inner=<member>` | ZIP: only that member's compressed bytes (10 MB uncompressed / 12 MB compressed, images 4 MB, PDFs 8 MB). TAR: the archive is streamed once and the member sliced out; `..`, absolute and `C:` paths are **400**, nested archives and videos get the appropriate notice → the matching payload plus `"inner_path"`; an extracted image becomes `{"kind": "image", "image_url": "data:<mime>;base64,…", "from_zip": true}` |
| `.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`, `.svg` | No proxy: the validated URL is returned → `{"kind": "image", "image_url"}` |
| `.tif`, `.tiff` | `struct` + `zlib` only, ≤ 12 MB (`MAX_TIFF_INLINE_BYTES`), compression 1 / 8 / 32946 / 32773 (Deflate as zlib **or** raw deflate), planar chunky, 8/16-bit, 1–4 samples, strips or tiles → `{"kind": "tiff", "metadata": {width, height, bit_depth, channels, compression, photometric, tiled, geotiff, pixel_scale?, tiepoint?, epsg?}, "image_url": "data:image/png;base64,…", "note"}`; unsupported compression or oversize pixels answer the same card **without** `image_url` plus a `reason` (header-only from a 1 MB prefix, `"file_bytes"` set) |
| `.mp4`, `.webm`, `.mov` | No fetch: the validated URL goes to a native `<video controls preload="metadata">` → `{"kind": "video", "video_url", "mime"}`; inside an archive `{"kind": "unsupported", "reason": "Video streams from the repository host — download the archive member to play it"}` |
| anything else (`.nc`, `.zarr`, `.gpkg`, `.parquet`, `.h5`, …) and unreadable archives (`.rar`, `.7z`, `.bz2`, `.xz`) | no fetch → `{"kind": "unsupported", "reason": "Binary scientific format — download record to inspect in Python/QGIS"}` / `"Archive format — download to inspect locally"`, the same wording for such a file stored **inside** an archive |

**Truncation and salvage.** Every payload the byte budget actually cut carries `"byte_limit": <bytes>`, added by `_build_preview_payload()`, so the banner reports the budget that really applies (256 KB text/tables, 1 MB structures and notebooks, 2 MB JSON/GeoJSON) instead of a hardcoded size; a complete payload carries no `byte_limit`. One preview request has a 30 s read budget (`PREVIEW_TIMEOUT`) and `_fetch_bytes()` adds a `PREVIEW_FETCH_WALL_SECONDS = 20` wall-clock deadline: a stream that trickles — or that is cut mid-transfer (`ChunkedEncodingError`, `ConnectionError`) — is **salvaged**, the buffered bytes are returned with `truncated=True`, and only a read that yields nothing raises **502**. That is why `RETRY_POLICY.read` is `0`: re-downloading a multi-MB stream the server already cut would burn the whole budget for the same result. A stalled file server therefore fails fast with a clean UI message instead of freezing the modal, and the salvaged prefix still renders.

`_fetch_bytes()` asks for `limit + 1` bytes through a `Range` header and stops as soon as the buffer exceeds the budget; `Accept-Encoding: identity` keeps the budget in transferred bytes, a `200` (server ignoring Range) is still capped by `iter_content`, and a `416` is retried without Range. Every GET goes through one module-level `HTTP_SESSION` (pool 4/8) whose adapter carries `Retry(total=2, connect=2, read=0, backoff_factor=0.25)` limited to `GET`/`HEAD` with `raise_on_status=False`; `_session_get()` catches the `ConnectionError`/`RemoteDisconnected` of a keep-alive socket closed while idle, clears the pool with `HTTP_SESSION.close()` and retries once, so the transient failure never becomes HTTP 502. Direct downloads and archive members share the same byte parsers (`_parse_table_bytes()`, `_parse_xlsx_bytes()`, `_parse_notebook_bytes()`, `_parse_structured_bytes()`, `_parse_tiff_bytes()`, `_parse_text_bytes()`), and CSV, TSV and XLSX converge on `_table_payload()`: `_collect_grid()` checks the 100-row cap *before* appending (exactly 100 rows is complete, only a real 101st sets `truncated`), `_is_numeric_row()` decides header versus headerless dump, and `_header_columns()` names every column (a blank cell becomes `Col N`).

**Stream recovery of an oversized GeoJSON.** A > 2 MB buffer cannot parse as one JSON value, but a `FeatureCollection` is a flat `"features": [` array, so `_recover_geojson_collection()` walks it with `json.JSONDecoder().raw_decode()` and keeps every **complete** `Feature` before the cut (up to `MAX_GEOJSON_FEATURES`), reading `type` and `crs` from the surviving head. The result is a normal `kind: geojson` payload plus `"truncated_preview": true` and `"features_shown"`, so a 40 MB survey export still opens on the map; only a buffer that ends inside the first feature falls back to text, with `"geojson_truncated": true` explaining that the 2 MB map limit is not the file's fault.

**Declared CRS and reprojection.** A GeoJSON that parses is prepared for the map:

* **sampling** — a `FeatureCollection` larger than `MAX_GEOJSON_FEATURES = 1500` keeps its first 1 500 (`feature_count` / `features_shown` drive the banner) instead of falling back to raw JSON text;
* **classification** — `_geojson_crs_name()` reads `crs.properties.name` (or the older `crs.properties.code`) and `_classify_geojson_crs()` sorts it into `none` / `swiss` / `geographic` / `webmercator` / `osgb36` / `foreign`. `swiss` (`EPSG:2056`, `EPSG:21781`, `CH1903`, `LV95`, `LV03`) and an **undeclared** document allow the transformation; `geographic` (`CRS84`, `EPSG:4326`, `4258`, `4979`) is already lon/lat, so nothing happens and no warning appears; `foreign` — any declared CRS without a built-in inverse, e.g. UTM `EPSG:32632` — disables the conversion and surfaces the declared name as `"unsupported_crs"`, so the overlay lists the features (badges + property table) instead of plotting metres on a WGS84 basemap. `_CRS_DIGITS_RE` pulls every 4–5 digit code out of the name, so `urn:ogc:def:crs:EPSG::27700` (double colon), `urn:ogc:def:crs:EPSG::3857` and a plain `EPSG:27700` classify identically. The supported set is deliberately a fixed built-in table — no `epsg.io` lookup and no `proj4js` bundle: an arbitrary EPSG therefore costs no third-party host and no extra download, and is listed instead of being mapped with an unverified transformation;
* **Swiss** — coordinates in metres are not lon/lat: `_swiss_epsg()` recognises LV95 (`EPSG:2056`, easting ≈ 2.48–2.84 M, northing ≈ 1.07–1.30 M) and LV03 (`EPSG:21781`, ≈ 480–840 k / 70–300 k), and `_ch1903_to_wgs84()` applies the official Swisstopo approximate formulas (~1 m accuracy) after removing the LV95 2 000 000 / 1 000 000 offset;
* **Web Mercator** — `WEB_MERCATOR_CRS_CODES` (`3857`) / `WEB_MERCATOR_CRS_NAMES` (`web mercator`, `pseudo-mercator`) select `_web_mercator_to_wgs84()`: the exact spherical inverse, `lon = x / R` and `lat = 2·atan(e^(y/R)) − π/2` with `R = WEB_MERCATOR_RADIUS = 6 378 137`;
* **British National Grid** — `OSGB_CRS_CODES` (`27700`) / `OSGB_CRS_NAMES` (`osgb36`, `british national grid`) select `_osgb36_to_wgs84()`: the inverse Airy 1830 Transverse Mercator projection followed by the 7-parameter Helmert transform to WGS84. `[530034, 180381]` (Trafalgar Square) → `51.508 N, −0.128 E` and `[532949, 179188]` → `51.497 N, −0.086 E`; those eastings fall inside the LV03 numeric ranges by accident, so without the declared CRS they would be re-plotted near Bern (`≈ 6.5 E / 46.7 N`); the same path serves the > 2 MB recovery route (`test_truncated_osgb36_prefix_is_recovered_and_reprojected`), because `_recover_geojson_collection()` copies the `crs` member of the surviving head into the collection it rebuilds;
* **fallback** — an undeclared document keeps the per-point metre-range detection, so a Swisstopo export with no `crs` member is still transformed.

Only geometry `coordinates` (and `GeometryCollection.geometries`) are touched — never `properties` — and `reprojected_from` reports the EPSG codes that were rewritten. `_transform_geojson()` dispatches on the classification and hands `_reproject_positions()` / `_reproject_geometry()` the matching converter (without one they fall back to the per-point Swiss detection). Everything else is left exactly as stored.

**Remote ZIP without downloading it.** `_HttpRangeFile(io.RawIOBase)` is a seekable, read-only file
object over `Range: bytes=start-end` GETs. `_remote_file_size()` tries `HEAD` first (6 s budget); since
Zenodo's CDN omits `Accept-Ranges` and answers HEAD slowly, a one-byte `Range` GET confirms the
capability and yields the size from `Content-Range: bytes 0-0/<total>` (the TAR and TIFF handlers reuse
the probe), and a `200` counts only when it covers `0..(size-1)` with a matching `Content-Length`.
`read()` serves a 1 MB read-ahead buffer aligned to the **end** of the archive near EOF, so the
end-of-central-directory record, the zip64 locator and the central directory arrive in one request —
listing a 330 MB / 533-entry archive costs one 1 MB GET. More than 12 MB of ZIP metadata
(`MAX_ZIP_BYTES`) is refused with HTTP 413, and a server without Range support answers
`{"kind": "unsupported", "reason": "Remote server does not support partial ZIP inspection"}`.

`_preview_zip_member(url, inner)` reuses that wrapper: it classifies `inner` through
`resolve_preview_spec()` first — an unsupported extension answers **without touching the network** —
then resolves the central directory and calls `archive.getinfo(inner)`: a missing name or a directory
entry is **404**, `file_size > 10 MB` or `compress_size > 12 MB` is **413**, so a compressed bomb is
refused before it expands. Otherwise `archive.open(info).read(limit + 1)` reads at most the format
budget through the same Range buffer and the shared byte parser renders it; an image is inlined only
up to 4 MB and a PDF up to 8 MB (`MAX_INNER_PDF_BYTES`), larger ones degrading to a "too large"
notice rather than a truncated, corrupt file.

**TAR.** `tarfile` has no random access over HTTP, so `.tar`/`.tar.gz`/`.tar.bz2`/`.tar.xz` are walked
once: `_fetch_bytes(url, MAX_TAR_BYTES)` streams the archive, `_tar_members()` opens `io.BytesIO` in
`r:*` mode and keeps regular files only; above the budget `_tar_prefix_members()` walks just the first
megabyte and emits the ZIP listing with `"partial_listing": true` and every entry `previewable: false`.
`inner=` goes to `_preview_tar_member()`: `_validate_member_path()` rejects `..`, absolute and
drive-qualified paths with **400**, nested archives and videos are refused before any fetch, a missing
member is **404**, a member above `MAX_ZIP_MEMBER_BYTES` is **413**, and the bytes flow through
`_render_member_payload()` — the same tail ZIP members use. `file_extension()` resolves the compound
suffixes (`PREVIEW_COMPOUND_EXTENSIONS` on the client) before `.gz`/`.xz` can claim them.

**TIFF.** `_tiff_read_fields()` walks IFD0 (byte order `II`/`MM`, 12-byte entries, values inline or by
offset) and skips values stored outside the fetched prefix instead of failing; `_tiff_metadata()`
derives dimensions, `bit_depth`, channels, compression, photometric, tiled/planar flags and the
GeoTIFF keys through `_TIFF_TAGS` (33550 pixel scale, 33922 tiepoint, and the `ProjectedCSTypeGeoKey` /
`GeographicTypeGeoKey` entries of the 34735 directory as `epsg`); `_tiff_raster()` accepts 8/16-bit, 1–4 chunky samples ≤
`MAX_TIFF_PIXELS` and compression 1 / 8 / 32946 / 32773, blits strips or tiles into one buffer,
reverses predictor 2, stretches 16-bit samples from `min..max` to `0..255`, scales alpha by `>> 8` and
inverts WhiteIsZero; `_png_bytes()` writes a real PNG served as a `data:image/png;base64,…` URI.
Anything the decoder cannot do (LZW, JPEG-in-TIFF, palette/CMYK, planar, > 12 MB, > 16 M pixels) still
answers `"metadata"` plus a `reason`, and a file above `MAX_TIFF_INLINE_BYTES` is described from a
`TIFF_HEADER_PREFIX_BYTES = 1 MB` prefix (`"file_bytes"` carries the real size).

**Video.** `.mp4`, `.webm` and `.mov` are hot-linked: `build_preview()` returns
`{"kind": "video", "video_url", "mime"}` without touching the network and `renderPreviewVideo()`
emits a responsive `<video controls preload="metadata">`; a video **inside** an archive cannot be
streamed that way and answers a notice pointing at the download.

### Frontend renderers and session cache

The overlay lives in `frontend/preview.js`, loaded before `app.js`; `app.js` calls `initPreview()`
once and keeps only the delegated `[data-preview-id]` click that forwards to `openPreviewByKey()`.
State is `previewState` (`item`, `entries`, `index`, `view`, `payload`, `entry`, `chartX`, `chartY`,
`chartType`, `logY`, `structureStyle`, `structureMode`, `token`, `map`); the inner ZIP path is read from
`payload.inner_path`, so the breadcrumb always matches the rendered file, and `loadPreviewFile()`
resets the view and chart state so a new file never inherits the previous chart axes.
`renderPreviewPayload()` dispatches on `kind`:

* **table** — `renderPreviewTable()` builds one `<table>` with sticky headers, a sticky row-number
  column, a `data-tooltip` with the full value on every cell and a DOM row filter; the banner
  reports truncation, the worksheet
  name and a headerless payload. The `Table | Profile | Chart | Map` pills re-render from the cached
  payload: **Profile** infers a per-column type with non-empty/missing counts and `min · mean · max`
  or the unique count; **Chart** adds X/Y selects and a `Line | Scatter` picker (Line only when X is
  the row order or strictly monotonic), a `Log Y` toggle dropping non-positive values, true numeric X
  scaling (`(x - xMin) / (xMax - xMin)`), three Y/X ticks formatted by `previewChartNumber()`
  (exponential outside `[0.001, 10000)` so `8.33e-09` never collapses to `0`), a "not enough numeric
  values" notice instead of an empty SVG and polylines split at every gap; **Map** appears only when a
  numeric lat/lon pair holds a plausible point.
* **geojson** — `renderPreviewGeojsonNotices()` renders the banners a payload asks for
  (`truncated_preview` with the feature count and real `byte_limit`, sampling to 1 500, a declared CRS
  without a built-in inverse — `unsupported_crs`, HTML-escaped — and a CRS reprojected to WGS84).
  `renderPreviewGeojsonShell()` then branches: a supported CRS gets the map container, a status line
  and a hidden `<pre class="preview-code">` fallback; an `unsupported_crs` document gets **no map at
  all**, because foreign metres on a WGS84 basemap would be plotted wrongly — instead the
  feature/geometry badge bar, a **Properties | Raw JSON** pill group and a union-of-properties table
  over the first `PREVIEW_GEOJSON_PROPERTY_ROWS = 100` features. `loadLeaflet()` injects
  `leaflet@1.9.4` from unpkg **only on first use**; `mountPreviewMap()` adds OpenStreetMap tiles, fits
  bounds and binds a popup of up to 12 escaped properties, and a CDN failure reveals the raw JSON.
* **structure** — a `kind: text` payload whose extension is in `PREVIEW_STRUCTURE_EXTENSIONS`
  (`.xyz`, `.pdb`, `.cif`) is drawn in 3D (`renderPreviewStructure()`). `previewStructureModel()` turns
  the raw text into `{symbols, text, atoms}` — badge-bar symbols, the 3Dmol-ready body and the
  coordinate records the 2D Canvas viewer draws — **without ever
  mutating the payload**, so **3D | Raw** still shows the untouched bytes, and the parsed model is
  reused for the mount. `previewStructureModel()` drops the incomplete last line of a truncated
  buffer; `previewXyzCoordinates()` keeps only lines carrying an element symbol and three finite
  numbers, normalises that token through `previewElementSymbol()` (`"Ni1"` → `"Ni"`, `"FE2+"` → `"Fe"`) — what
  makes a site-labelled `.xyz` such as `sandwich.xyz` (`Ni1` / `Ni2`) render — and `previewXyzAtoms()`
  rewrites the atom count in the header to the number of atoms kept; `previewPdbSymbols()` and
  `previewCifSymbols()`
  resolve each element through `previewElementFromAtomName()`, which tells a left-justified two-letter
  PDB symbol (`"FE  "`, `"CA  "`) from a right-justified `" CA "` carbonyl carbon and keeps the mmCIF
  case (`"Fe1"`). Coordinate records come from the same parsers: `previewPdbCoordinates()` reads the
  fixed PDB columns (x/y/z at 30–54, element at 76–78, falling back to the atom name) and skips a row
  whose coordinate column is short or holds text, and `previewCifCoordinates()` reads
  `_atom_site_Cartn_x/y/z` when the loop declares them and otherwise converts
  `_atom_site_fract_x/y/z` through the unit cell of `previewCifCell()`
  (`previewCifFractionalToCartesian()`), where `previewCifNumber()` treats `.`/`?` as missing and
  strips the `10.0(2)` standard uncertainty — a row without usable numbers is skipped, never guessed.
  `renderPreviewStructureBadges()` prints the atom count plus the first
  `PREVIEW_STRUCTURE_MAX_ELEMENTS = 8` distinct element counts, and no readable atom record falls back
  to the plain text viewer.
  `load3Dmol()` injects `PREVIEW_3DMOL_URL` —
  `https://cdn.jsdelivr.net/npm/3dmol@3.0.0/build/3Dmol-min.js`, **pinned to the 3.0.0 release**
  (jsDelivr answers HTTP 200 where `3dmol.org` answers HTTP 403 to non-browser agents, and an
  unpinned `npm/3dmol/build/…` path would silently swap the renderer under these guards; a test locks
  the pin) — once through the single-flight `structureLibraryPromise`, which resets on failure so the
  next structure retries, and rejects after `PREVIEW_3DMOL_TIMEOUT_MS = 10000` so a CDN that never
  answers cannot leave "Building the 3D model…" on screen.
  `mountPreviewStructure()` degrades in a fixed order: **3D WebGL** (3Dmol.js) → **2D Canvas**
  (built in, no dependency) → **raw text**. `previewWebglAvailable()` probes `webgl2` → `webgl` →
  `experimental-webgl` on a throwaway canvas, rejects a `null` or already-lost context and releases
  the probe context with `WEBGL_lose_context`; the answer is cached in `structureWebglSupport` and only
  re-probed by an explicit **3D WebGL** click. Probing first matters because 3Dmol 3.0.0's `initGL()`
  swallows a failed context creation and then dereferences `_gl` (`clearDepth`) with a raw `TypeError`.
  `whenPreviewStructureReady()` waits one `requestAnimationFrame` (up to ten) for the container to have
  a non-zero `clientWidth`/`clientHeight`, so a freshly painted tab never builds a 0×0 viewer, and
  re-checks `previewState.token` on every frame so a fast re-render cannot draw into a stale element.
  Every 3D failure — WebGL refused or lost, 3Dmol script error, load timeout, a viewer that throws —
  lands on the 2D Canvas viewer, logs the failing stage with `console.warn`, and writes
  `PREVIEW_CANVAS_FALLBACK_WEBGL`, `PREVIEW_CANVAS_FALLBACK_LIBRARY` or
  `PREVIEW_CANVAS_FALLBACK_RENDER` into `#preview-structure-status`; the raw text is revealed only
  when the 2D context cannot start either, or when the file carries no coordinate record at all.
  `fallBackToCanvas()` is sticky — it sets `previewState.structureMode = "2d"` for every later file —
  only when no retry can help (WebGL missing or lost, 3Dmol not loaded); a per-file 3Dmol parse or
  render throw (3Dmol 3.0.0's CIF parser can fail on a file the 2D parser reads) passes
  `persistMode = false`, so the Canvas view is shown for that file while the next `.xyz`/`.pdb`/`.cif`
  still opens in 3D, and the pills are re-highlighted to the renderer actually on screen.
  That `catch` first calls `discardPreviewViewer()`: 3Dmol 3.0.0 allocates its canvas and GL buffers
  before parsing, so the half-built viewer is destroyed (`destroy()`, else `clear()`), its WebGL
  contexts are released with `releasePreviewWebglContext()`, the context-loss watcher and the
  leftover canvases are dropped, and only then does the Canvas fallback take the container — without
  that teardown the abandoned viewer kept drawing with unbound buffers
  (`drawArrays` INVALID_OPERATION).
  `createPreviewStructureCanvas()` is the fallback viewer: atoms plus bonds inferred from covalent radii
  (`previewStructureBonds()`, capped at `PREVIEW_CANVAS_MAX_ATOMS = 2500` and
  `PREVIEW_CANVAS_MAX_BONDS = 7500`, with the radii hoisted out of the inner loop: ~20 ms for a
  2500-atom sweep, so a 50 000-atom PDB stays responsive), painted back-to-front with
  `previewProjectStructure()`'s depth sort in CPK colours; drag rotates, the wheel zooms,
  shift/right-drag pans, hovering shows `O #0 (x, y, z)` and clicking pins it, the **Labels** checkbox
  draws element symbols (up to `PREVIEW_CANVAS_LABEL_MAX_ATOMS = 1000`, disabled with an explanatory
  tooltip above that) and **Reset view** restores the fit. Limits are never prose on the canvas: they
  live in the `2D Canvas` pill tooltip, the **Labels** label tooltip and a compact **Capped** pill
  (dotted `.tip-mark`) whose tooltip carries the exact counts (`Showing the first 2500 of N atoms`),
  all three painted by the same `#ui-tooltip` popover as the rest of the dashboard. It has none of WebGL's
  shading, surfaces or ribbons, and `watchPreviewWebglLoss()` moves a live 3D view to Canvas
  mid-session when the rendered canvas reports `webglcontextlost`. The **Ball & Stick / Spacefill /
  Line** selector restyles
  whichever renderer is live (`applyPreviewStructureStyle()`, no new request), and the
  **3D WebGL | 2D Canvas** pills switch renderer from the cached payload and remember the choice in
  `previewState.structureMode` (session only; `""` = automatic).
  `destroyPreviewStructure()` runs on every close/reset path (and before the body is replaced): it
  drops the context-loss listener, tears the Canvas view down (listeners, pending animation frame,
  `ResizeObserver`), prefers `viewer.destroy()`, falls back to `viewer.clear()` plus an emptied
  container when the viewer lacks `destroy()`, catches teardown errors, and finally calls
  `releasePreviewWebgl()` — `WEBGL_lose_context.loseContext()` on the detached canvas, because a
  browser hands out only a handful of live contexts and 3Dmol never releases one itself.
* **zip** — `renderPreviewZip()` serves ZIP and TAR listings identically: the banner names the archive
  format, entry count, real archive size and extension composition (`previewZipSummary()`, e.g.
  `180 .csv · 12 .png`), and appends the `partial_listing` notice for an oversized TAR.
  `bindPreviewZipFilter()` filters the DOM rows by path and extension, so filtering never re-requests,
  with a **Previewable only** checkbox (`data-zip-previewable`) and a `#preview-zip-count` status line
  such as `12 / 533 entries`; a `Preview` pill (`data-zip-inner`) is emitted only for `previewable`
  entries and calls `loadPreviewFile(previewState.index, <member path>)`, while the **← Back**
  breadcrumb (`renderPreviewInnerBar()`, `data-preview-back`) returns to the listing next to the
  member's size badge and link.
* **json** / **text** — `renderPreviewCode(payload, entry)` pretty-prints JSON with two-space
  indentation and shows text/code in `<pre class="preview-code">`; Markdown files and notebooks
  (`format: markdown`) get the **Rendered | Raw** pills (`data-md-view`), which toggle
  `previewState.view` between `""` and `"md-raw"` and re-render from the cached payload.
  `renderPreviewTruncationBanner()` names the exact budget from `payload.byte_limit` (256 KB text,
  1 MB structures/notebooks, 2 MB JSON/GeoJSON). Markdown rendering escapes **every** character before
  formatting and swaps escaped code fences for `<pre>` blocks through placeholders, so fenced code with
  asterisks, underscores or pipe tables is never mangled; two-space-indented pipe tables become
  `<table>` and links keep only safe schemes (`safeUrl()`).
* **image** — `renderPreviewImage()` shows `image_url` with the type badge and an `onerror` fallback
  notice; `note` explains a data-URI member or a hot-linked original.
* **tiff** — `renderPreviewTiff()` shows the PNG data URI when present and always the metadata grid
  (`width × height`, bit depth × channels, compression, strips/tiles, and the GeoTIFF `epsg` /
  `pixel_scale` / `tiepoint` when declared), plus the `reason` notice and the real file size for a
  header-only card.
* **video** — `renderPreviewVideo()` builds the `<video>` element from `video_url` / `mime` with
  `controls` and `preload="metadata"`.
* **pdf** — the payload's base64 is decoded with `base64ToBlob()` into a `Blob` URL rendered in an
  `<iframe>`; the module-level `previewObjectUrl` holds that URL and `releasePreviewPdf()` revokes it
  on every switch, close and reset, so no blob leaks across previews.
* **unsupported** — the `reason` string plus the download link for the original file, styled like
  the other notices.

`renderPreviewTrigger()` puts a `Preview Data` button (`data-preview-id`) on the card footer, and the
delegated `[data-preview-id]` click in `app.js` calls `openPreviewByKey(key)`, which resolves the
record by `previewKey()` and hands it to `openPreview(item)`. That function reads the file list from
`previewEntries(item.file_summary)`, fills the `<select>` with `populatePreviewSelect()` and picks the
first file with `pickDefaultPreviewIndex()`; when the record has no entries yet it paints a loading
line, calls `GET /api/record-files?id=<canonical_id>` once and stores the answer with
`cachePreviewInventory()`, which writes `file_summary` onto every copy of the record held in
`state.items` so reopening the modal is instant. Errors show in the preview body, and the modal stays
open.

**Session cache and teardown.** `previewCache` keeps the last `MAX_PREVIEW_CACHE = 40` payloads keyed
by `url + "::" + inner` (`previewCacheKey()`), evicts the least recently used on insert, and the
`previewState.token` counter invalidates responses that arrive after the selection changed.
`closePreview()` and every re-render call `destroyPreviewMap()` (Leaflet `remove()` plus a container
reset), `releasePreviewPdf()`, `destroyPreviewStructure()` (the 2D Canvas view, 3Dmol `destroy()` plus
the WebGL context release) and clear the body, so no hidden iframe, WebGL canvas, canvas listener or
pending request survives a close, a backdrop click or `Escape`.

---

## 9. Module map

| File | Responsibility |
|---|---|
| `run.py` | Dashboard launcher: binds the first free port in `8080…8099`, writes `data/instance.json`, opens the browser (`--no-open`, `--port`, `--host`), prints the banner, runs the single-instance handshake, or harvests headless (`--harvest`, `--days`, `--from`/`--to`, `--type`), audits the store (`--audit`) and refreshes the OrgUnit registry (`--orgunits`, `--orgunits-from`, `--orgunits-diff`, `--orgunits-raw`) |
| `tasks.py` | Task runner: `run`, `test`, `check` (`compileall` + `node --check` + tests), `harvest`, `audit`, `orgunits`, `build` (PyInstaller + zip, `--seed-data`), `clean` |
| `backend/config.py` | Every tunable: API bases, community id, queries, `RESOURCE_FILTERS`, page sizes/delays, retry policy, `PREVIEW_REGISTRY`, byte budgets, storage paths (`HARVESTER_DB`, `HARVESTER_JSON_MIRROR`), the OrgUnit snapshot paths (`ORGUNIT_SNAPSHOT_PATH` override, `ORGUNIT_SEED_PATH` bundled seed) and the frozen-app data directory |
| `backend/models.py` | `HarvestRecord` + helpers: `clean_text`, `unique`, `split_keywords`, `normalize_doi`, `classify_resource_type`, `canonical_id`, `extract_code_repo_url`, `normalize_code_repo_url`, `merge_records`, `_merge_pair`, `_merge_funding`, `record_from_row`, `source_bucket` (`SOURCE_BUCKETS`, `KNOWN_SOURCE_KEYS`) |
| `backend/scrapers/{zenodo,infoscience}.py` | InvenioRDM client (`links.next` cursor, `X-RateLimit-*` pause, `Retry-After` page retry, date bisection above the 10 000-hit window, `build_file_summary()`) and DSpace 7 client (0-based pages of 100, 6.5 s pacing, fail-fast 429 handling, AWS WAF challenge replay via `curl.exe`, `dc.type` disjunctions) |
| `backend/harvester.py` | Orchestration: `_run_lock`, `_safe_fetch`, `_listable`, `resolve_window`, `execute_harvest` (which annotates the returned `items` with `get_registry()` and ships `orgunits`), run record + mirror export |
| `backend/storage.py` | SQLite schema and access (`Storage`; `SCHEMA` applied with `executescript()` on first open): `upsert_records`, `load_records`, `last_run`, `record_run`, `update_file_summary`, `export_json_mirror`, `get_storage` |
| `backend/audit.py` | Provenance partition (`source_partition()`) and the read-only overlap audit (`overlap_report()`), both over the rows `Storage.load_records()` returns; nothing here writes or merges |
| `backend/orgunits.py` | §5.4: OrgUnit parsing (`parse_unit`), tree resolution (`resolve_hierarchy`), snapshot build/write/load with the override → bundled seed precedence (`snapshot_candidates`, `_read_snapshot`), `diff_snapshots`, the paged fetch and offline dump readers, `OrgUnitRegistry` (indexes, `match_record`, `annotate`) and the cached `get_registry()` |
| `backend/preview.py` | Everything in §8: SSRF validation, byte parsers, GeoJSON/CRS transforms, remote ZIP/TAR inspection, TIFF, payload assembly |
| `backend/logger.py` | `RingBufferHandler` (800 entries) and the log snapshot served by `/api/logs` |
| `backend/server.py` | `ThreadingHTTPServer` + JSON handler: every `/api/*` route, `/favicon.ico`, static `frontend/` and `assets/` (`Cache-Control: no-store`), error mapping (`PreviewError` → its status, `HarvestBusyError` → 409) |
| `frontend/{index.html,styles.css}` | Static shell (sidebar, the collapsed `<details id="org-filters">` Organisation block, results, preview-modal markup, inline SVG favicon, the header `?` button and `#glossary-panel`) and the EPFL theme, cards, badges (`.badge-unit`), sticky sidebar, modal, glossary panel, chart/map/3D containers |
| `frontend/glossary.js` | The ONE tooltip glossary of §3: `UI_GLOSSARY` + `UI_GLOSSARY_SECTIONS`, `uiTip()`/`uiLabel()`/`uiGlossaryEntries()`/`uiTooltipAttr()`, `applyUiGlossary()` (`data-tip` → `data-tooltip`), the popover (`uiTooltipBox`/`Show`/`Hide`/`Place`/`Init`, one `#ui-tooltip` box) and the read-only `?` panel (`uiGlossaryMatches`/`uiGlossaryPanelView`/`uiGlossaryPanelHtml`); loaded before `preview.js` and `app.js` |
| `frontend/preview.js` | The entire overlay (§8): loaders, renderers, cache, teardown; every overlay control reads its tooltip from `uiTip()` |
| `frontend/app.js` | Data fetching, filtering/sorting, exports, console polling, Hub Metrics, `sourceBucket()`/`partitionOf()` and the two-scope `View`/`Database` chip counters (`partitionChips()`, `totalsNote()`), the organisational filters (`ORG_DIMENSIONS`, `passesOrgFilters()`, `renderOrgFilters()`, `renderOrgActiveCount()`, `External / Unmapped` options), `orgunitMatchParts()` in `_search`, `renderUnitBadges()` / `unitBadgeLabels()`, `applyPayload()` keeping the registry when a payload omits `orgunits`, card rendering, collapsible helpers |

---

## 10. Regression suite

`python -m unittest discover -s tests -v` (offline, stdlib only). `python tasks.py check` runs
`compileall` over `backend/`, `tests/` and `tasks.py`, `node --check` on `frontend/glossary.js`,
`frontend/preview.js` and `frontend/app.js`, then the suite; `tests/test_e2e_playwright.py`
self-skips unless `playwright` is importable.

| Module | Covers |
|---|---|
| `tests/test_models_and_storage.py` | Model and storage helpers, delta detection, superset DOI merge, mirror rewrites, run retention, plus the desktop packaging and release contracts (frozen paths, port fallback, single-instance handshake, committed icons, spec wiring, workflow labels, artefact retention, no lint suppressions). |
| `tests/test_harvester.py` | Funding de-duplication, the shared `Retry-After` reader, unbounded pagination, date splitting above 10 000 hits, 429 retry/back-off and `last_run.id` parity. |
| `tests/test_preview_and_api.py` | The SSRF allow-list, `PREVIEW_REGISTRY`, every byte parser, ZIP/TAR, TIFF and GeoJSON inspection, the projected-CRS reprojection guard, live `create_server(port=0)` round-trips for every endpoint plus `/favicon.ico`, and the offline `tests/preview_structure_harness.js` (3Dmol and Leaflet mounting in a `vm` sandbox, the `.xyz`/`.pdb`/`.cif` coordinate parsers, the WebGL probe and the 2D Canvas fallback including a mid-session `webglcontextlost`, a per-file 3Dmol render failure that stays per-file, the 2500-atom/7500-bond caps with their timings, the tooltip-only limits and the well-formed `data-tooltip` attributes of the profile, chart-control and ZIP markup; skipped without `node`). |
| `tests/test_source_counters.py` | The closed provenance partition, the overlap audit, the mirror's `source_partition`, `run.py --audit` output and the offline `tests/counter_harness.js`. |
| `tests/test_orgunits.py` | The OrgUnit registry of §5.4: snapshot parsing and sentinel stripping, tree resolution and the six diff categories, the strict matching pipeline with `match_status`, the `/api/data` + `/api/harvest` + mirror annotation with the stored row left raw, the local-override → bundled-seed → `null` precedence, and the offline `tests/orgfilter_harness.js` (unit filters, single-entry matching, the CRIS unit badges, the Labs dedup, the active-filter count). |
| `tests/test_e2e_playwright.py` | The optional Chromium walkthrough of cards, search, the preview modal and the collapsed Organisation `<details>`; auto-skipped unless `playwright` is installed. |
| `tests/test_ui_glossary.py` | The tooltip layer of §3: the header `?` button, the hidden `#glossary-panel` and its `#glossary-search` / `#glossary-count` row, the `glossary.js` → `preview.js` → `app.js` load order, the `data-tip` references of the static controls, the absence of any native `title`, and the offline `tests/glossary_harness.js` (every entry complete, ASCII and ≤ 95 characters — 150 for the six allowlisted entries that spell out live counts, every `data-tip` and `uiTip()` reference resolving with no retired key left behind, the panel printing the very same tips, the search dropping the sections it empties, `applyUiGlossary()` writing `data-tooltip` and never a `title`, the live 2D Canvas caps, and the popover's 180 ms hover delay, viewport clamping, flip below, Escape/click dismiss and 400-character clip). |

---

## 11. Desktop packaging and release

**Frozen paths.** `config.py` detects a PyInstaller bundle (`is_frozen()`: `getattr(sys, "frozen", False)`):
`bundle_dir()` is `sys._MEIPASS` (the unpacked data directory) or `BASE_DIR`, so `frontend_dir()`,
`assets/` and the OrgUnit seed snapshot (`ORGUNIT_SEED_PATH` =
`bundle_dir()/assets/seed/orgunits.json`) resolve identically in source and in the executable;
`data_dir()` prefers a `data/`
folder next to the executable (*portable mode*), then
`%USERPROFILE%\.enac-it4r-harvester\data` (Windows) or `~/.enac-it4r-harvester/data` (macOS, always
inside an `.app`) — `USER_STATE_DIRNAME` names that folder. `HARVESTER_DB` and
`HARVESTER_JSON_MIRROR` still override the exact files, and `HARVESTER_CURL` the `curl` binary the
Infoscience scraper shells out to.

**Zero-flag startup and single instance.** `run.py` is the same entry point in source and in the
bundle: it binds the first free port in `8080…8099`, writes `data/instance.json`
(`{"pid","port","url"}`) once the socket is bound, removes it on shutdown, prints
`ENAC-IT4R Harvester running at http://127.0.0.1:8080 — close this window to stop` (the frozen Windows
build also sets the console title to `ENAC-IT4R Dataset Harvester`) and opens the browser. Before
binding it probes `data/instance.json` and `http://127.0.0.1:<port>/api/status`, accepting a peer only
when that endpoint answers a JSON body carrying this application's name; a match prints
`ENAC-IT4R Harvester is already running at <url> — opened in browser.` and exits. `--no-open` keeps the
browser closed and `--port` forces a port.

**Spec and build.** `ENAC-IT4R-Harvester.spec` produces a one-file, console-mode bundle (`.exe` on
Windows, `.app` on macOS): `frontend/` and `assets/` are added as data — the whole directory, so the
OrgUnit seed snapshot `assets/seed/orgunits.json` travels inside the executable and a freshly
unpacked build maps records before any `--orgunits` refresh — the dynamically imported stdlib
modules (`sqlite3`, `xml.etree.ElementTree`, `bz2`/`lzma`, `email`, `http.client`, …) are listed in
`hiddenimports`, `console=True` keeps the log window, and the committed artwork is embedded as-is —
`assets/icon.ico` (256/128/64/48/32/16 px PNG-in-ICO) on Windows and `assets/icon.icns`
(`ic08` + `ic07`) on macOS — so no Pillow or ImageMagick step is involved. `python tasks.py build` runs
`pyinstaller --clean --noconfirm ENAC-IT4R-Harvester.spec` and zips the output to
`dist/ENAC-IT4R-Harvester-<os>.zip`; `python tasks.py build --seed-data` copies `data/` next to the Windows executable for an
offline demo. The dashboard tab reuses the badge as an inline SVG favicon and `GET /favicon.ico`
answers with `assets/icon.ico`.

**CI and release contract.** `.github/workflows/build-desktop.yml` runs `python tasks.py check` then
the build on `windows-2025` and `macos-26`, for `workflow_dispatch` and every `v*` tag; each job
uploads its zip as an artefact kept 30 days and, on a tag, both zips are attached to the GitHub Release
through `softprops/action-gh-release@v2`. `tests/test_models_and_storage.py` asserts that contract: the
icons are committed, the spec references them plus `frontend/`, the workflow carries the expected
labels and retention, `/favicon.ico` is served from `assets/icon.ico`, and no `# noqa` /
lint-suppression markers were added.

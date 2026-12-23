"""Central configuration for the ENAC-IT4R Dataset & Repository Harvester.

Every upstream constraint in this module was verified against the live APIs
(see ``docs/TECHNICAL_ARCHITECTURE.md`` section 7 and ``docs/recon/``). No
credentials, tokens or environment-specific values are required: both
repositories are queried anonymously.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Project layout
# ---------------------------------------------------------------------------
#: Repository root: ``run.py``, ``backend/``, ``frontend/`` and ``data/``.
BASE_DIR = Path(__file__).resolve().parent.parent

#: Per-user state folder of the frozen desktop build (``~/.enac-it4r-harvester``).
USER_STATE_DIRNAME = ".enac-it4r-harvester"


def is_frozen() -> bool:
    """True inside a PyInstaller bundle (the double-clickable desktop build).

    The bootloader sets ``sys.frozen`` before the entry point runs, so every
    path below resolves correctly on the very first import of this module.
    """
    return bool(getattr(sys, "frozen", False))


def bundle_dir() -> Path:
    """Root of the read-only assets: ``sys._MEIPASS`` when frozen, else the repo.

    A ``--onefile`` executable unpacks its bundled ``datas`` into
    ``sys._MEIPASS`` before Python starts, so ``frontend/`` is found there.
    """
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", BASE_DIR))
    return BASE_DIR


def frontend_dir() -> Path:
    """``frontend/`` next to ``backend/`` (source) or inside the bundle (frozen)."""
    return bundle_dir() / "frontend"


def data_dir() -> Path:
    """Writable state folder for ``harvester.db`` and ``dataset_cache.json``.

    Source runs keep ``<repo>/data`` exactly as before. The desktop build first
    honours a ``data/`` folder sitting next to the executable - that is what
    makes a portable copy (unzipped demo folder, USB stick, pre-seeded demo
    database) self-contained - and otherwise falls back to the per-user folder,
    because an ``.app`` bundle and its read-only Gatekeeper-translocated copy
    are not safe places to write.
    """
    if not is_frozen():
        return BASE_DIR / "data"
    portable = Path(sys.executable).resolve().parent / "data"
    if portable.is_dir():
        return portable
    return Path.home() / USER_STATE_DIRNAME / "data"


FRONTEND_DIR = frontend_dir()
DATA_DIR = data_dir()

DB_PATH = Path(os.environ.get("HARVESTER_DB", DATA_DIR / "harvester.db"))
JSON_MIRROR_PATH = Path(
    os.environ.get("HARVESTER_JSON_MIRROR", DATA_DIR / "dataset_cache.json")
)

#: Handshake file of the single-instance check: written by the server once its
#: socket is bound, deleted on shutdown, read by a launcher that starts later.
INSTANCE_PATH = DATA_DIR / "instance.json"

APP_NAME = "ENAC-IT4R Dataset & Repository Harvester"
APP_VERSION = "1.5.0"

# ---------------------------------------------------------------------------
# Local web server
# ---------------------------------------------------------------------------
HOST = "127.0.0.1"
PORT = 8080

# ---------------------------------------------------------------------------
# HTTP identity shared by both clients
# ---------------------------------------------------------------------------
USER_AGENT = (
    "ENAC-IT4R-Harvester/1.5 (EPFL ENAC-IT4R; research data & software outreach; "
    "mailto:enacit@epfl.ch)"
)
REQUEST_TIMEOUT = 60
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json",
}

# ---------------------------------------------------------------------------
# Zenodo (InvenioRDM) - EPFL community
# ---------------------------------------------------------------------------
ZENODO_COMMUNITY = "epfl"
ZENODO_API_BASE = "https://zenodo.org/api"
ZENODO_COMMUNITY_RECORDS_URL = (
    f"{ZENODO_API_BASE}/communities/{ZENODO_COMMUNITY}/records"
)
ZENODO_PAGE_SIZE = 25           # anonymous hard cap: size > 25 -> HTTP 400
ZENODO_FIRST_PAGE = 1           # strictly 1-indexed: page=0 -> HTTP 400
ZENODO_DELAY_SECONDS = 2.0      # polite pacing between pages
ZENODO_RATE_LIMIT_FLOOR = 3     # pause when X-RateLimit-Remaining <= 3
ZENODO_RATE_LIMIT_PAUSE = 15.0  # seconds to cool down
#: ``page * size`` must stay below 10 000: InvenioRDM refuses (or silently
#: empties) deeper offsets. A window holding more hits than that is split by date
#: instead of being truncated, so an ``All Time`` harvest still reaches every
#: record.
ZENODO_HIT_WINDOW = 10_000
ZENODO_MAX_SPLIT_DEPTH = 8      # 2**8 date windows: ~11.7 M records per horizon
#: A 429 carries ``Retry-After``: waiting that long and retrying the same page
#: keeps the cursor, where fail-fast would drop the rest of the window.
ZENODO_RATE_LIMIT_RETRIES = 3
ZENODO_SORT = "newest"

# ---------------------------------------------------------------------------
# EPFL Infoscience (DSpace 7 CRIS)
# ---------------------------------------------------------------------------
INFOSCIENCE_BASE = "https://infoscience.epfl.ch"
INFOSCIENCE_API_BASE = f"{INFOSCIENCE_BASE}/server/api"
INFOSCIENCE_SEARCH_URL = f"{INFOSCIENCE_API_BASE}/discover/search/objects"
INFOSCIENCE_CONFIGURATION = "researchoutputs"
INFOSCIENCE_PAGE_SIZE = 100     # never >100: DSpace clamps objects but not offset
INFOSCIENCE_FIRST_PAGE = 0      # strictly 0-indexed
INFOSCIENCE_DELAY_SECONDS = 6.5  # host-wide 429 after ~13 calls / 2 minutes
INFOSCIENCE_SORT = "dc.date.accessioned,desc"

# AWS WAF Bot Control: requests may be answered with a CAPTCHA challenge that the
# OS-native TLS stack (curl / Schannel) is allowed to pass.
WAF_ACTION_HEADER = "x-amzn-waf-action"
WAF_CHALLENGE_STATUSES = (202, 405)
CURL_BINARY = os.environ.get("HARVESTER_CURL", "curl")

# DSpace CRIS sentinel that must never reach the UI or the database.
PLACEHOLDER_VALUE = "#PLACEHOLDER_PARENT_METADATA_VALUE#"

# ---------------------------------------------------------------------------
# Local EPFL organizational registry (Infoscience OrgUnit entities)
# ---------------------------------------------------------------------------
#: ``python run.py --orgunits`` reads every OrgUnit of the CRIS from the same
#: discover endpoint, one page at a time: ``f.entityType=orgunit,equals``.
ORGUNIT_PAGE_SIZE = 100
#: Same CloudFront guard as a harvest: ~13 calls per two minutes is the ceiling.
ORGUNIT_DELAY_SECONDS = INFOSCIENCE_DELAY_SECONDS
ORGUNIT_FETCH_RETRIES = 3
ORGUNIT_FETCH_RETRY_PAUSE = 15.0
#: Versioned local snapshot of the registry (never written by a harvest).
ORGUNIT_SNAPSHOT_PATH = Path(
    os.environ.get("HARVESTER_ORGUNITS", DATA_DIR / "orgunits.json")
)
#: Committed seed copy of the same snapshot, read when the local override is
#: absent so a fresh clone or an unpacked desktop build maps records offline
#: without running ``--orgunits`` first. ``assets/`` is bundled as data by
#: ``ENAC-IT4R-Harvester.spec``, so the seed travels inside the executable too;
#: ``ORGUNIT_SNAPSHOT_PATH`` always wins over it and neither file is ever
#: written by a harvest - only ``python run.py --orgunits`` writes the override.
ORGUNIT_SEED_PATH = bundle_dir() / "assets" / "seed" / "orgunits.json"

# ---------------------------------------------------------------------------
# Resource type taxonomy
# ---------------------------------------------------------------------------
# ``query`` fragments are injected verbatim into the Lucene (Zenodo) and Solr
# (Infoscience) query strings. Findings behind each entry are documented in
# docs/TECHNICAL_ARCHITECTURE.md (sections 6.1 - 6.3).
RESOURCE_FILTERS = {
    "dataset": {
        "label": "Datasets Only",
        "pill": "Datasets",
        "description": "Research data, including COAR dataset subtypes.",
        "zenodo_query": "resource_type.type:dataset",
        "infoscience_query": "dc.type:dataset",
        "classes": ["dataset"],
    },
    "software": {
        "label": "Software Only",
        "pill": "Software",
        "description": "Research software, source code and software papers.",
        "zenodo_query": "resource_type.type:software",
        "infoscience_query": "dc.type:software",
        "classes": ["software"],
    },
    "model_workflow": {
        "label": "Models & Workflows",
        "pill": "Models & Workflows",
        "description": "Invenio models/workflows; Infoscience models minus patents.",
        "zenodo_query": "(resource_type.type:model OR resource_type.type:workflow)",
        "infoscience_query": (
            "(dc.type:model OR dc.type:workflow) AND NOT dc.type:patent"
        ),
        "classes": ["model", "workflow"],
    },
    "other": {
        "label": "Other Research Products",
        "pill": "Other Products",
        "description": (
            "Posters, presentations, images, videos and non-student 'other' records."
        ),
        "zenodo_query": (
            "(resource_type.type:other OR resource_type.type:image "
            "OR resource_type.type:video OR resource_type.type:poster "
            "OR resource_type.type:presentation)"
        ),
        "infoscience_query": 'dc.type:other AND NOT dc.type:"student work"',
        "classes": ["other"],
    },
    "all": {
        "label": "All Works",
        "pill": "All Works",
        "description": (
            "Every listable research output (datasets, software, models, "
            "workflows, other products) — never journal articles or student work."
        ),
        # Never an unfiltered query: an empty Infoscience clause returns ~197 000
        # journal articles and harvesting them all would take hours, so the type
        # filter stays even though pagination itself is no longer capped.
        "zenodo_query": (
            "(resource_type.type:dataset OR resource_type.type:software "
            "OR resource_type.type:model OR resource_type.type:workflow "
            "OR resource_type.type:other OR resource_type.type:image "
            "OR resource_type.type:video OR resource_type.type:poster "
            "OR resource_type.type:presentation)"
        ),
        "infoscience_query": (
            '((dc.type:dataset OR dc.type:software OR dc.type:model '
            "OR dc.type:workflow OR dc.type:other) "
            'AND NOT dc.type:"student work" AND NOT dc.type:patent)'
        ),
        "classes": ["dataset", "software", "model", "workflow", "other"],
    },
}
DEFAULT_RESOURCE_FILTER = "dataset"
ALL_RESOURCE_CLASSES = ["dataset", "software", "model", "workflow", "other"]

# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------
SCHEMA_VERSION = "1.5"
LOG_BUFFER_SIZE = 800
ABSTRACT_LIMIT = 1200

# ``harvest_runs`` keeps a bounded audit trail: repeated zero-change runs are
# coalesced into their predecessor and older rows are pruned beyond this cap
# (see ``Storage.record_run``).
MAX_HARVEST_RUNS_HISTORY = 25

# Per query scope ``(resource_type, date_from, date_to)`` only the previous and
# the current run are kept, so re-running one window never piles up rows.
MAX_RUNS_PER_SCOPE = 2

# Fields compared on every upsert: a difference marks the row ``updated``.
# ``file_summary`` is included so a new upload (or a refreshed inventory with
# preview ``entries``) is persisted and surfaced as an update.
TRACKED_FIELDS = (
    "title",
    "abstract",
    "affiliations",
    "unit_managers",
    "doi",
    "publication_date",
    "resource_type",
    "funding",
    "code_repo",
    "file_summary",
    "keywords",
    "url",
)

# Display labels for the repository origin badge.
SOURCE_LABELS = {
    "zenodo": "Zenodo (EPFL Community)",
    "infoscience": "Infoscience (DSpace 7)",
    "merged": "Infoscience + Zenodo",
}

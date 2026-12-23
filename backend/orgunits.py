"""Local EPFL organizational registry built from the Infoscience OrgUnit API.

The registry is a *local snapshot* of the CRIS OrgUnit entities
(``f.entityType=orgunit,equals``): fetched on demand (``python run.py
--orgunits``), stored in the git-ignored ``data/orgunits.json`` and never
written by a harvest. The committed copy in ``assets/seed/orgunits.json``
answers when the local override is absent, so a fresh clone and the packaged
executable map records offline. Nothing here invents metadata: a value the CRIS
does not publish stays ``None``/``[]``.

* **parse** - one ``indexableObject`` becomes a unit with its query columns and
  the provenance needed to audit them (localized titles, the
  ``cris.virtual.parent-organization`` chain with
  ``#PLACEHOLDER_PARENT_METADATA_VALUE#`` stripped, the reported parent);
* **resolve** - the tree is walked from
  ``organization.parentOrganization[].authority``; an authority that is absent,
  unknown or not a UUID (``will be referenced::ACRONYM::<X>``) leaves the parent
  unresolved and flagged, and only then does the published ancestor chain
  supply the faculty/institute;
* **match** - a record is mapped onto registry units by one strict pipeline
  (:data:`MATCH_PRIORITY`): the CRIS link of an Infoscience or merged row, an
  exact name/acronym, a hyphenated code, then the segments of a free-text
  affiliation. Nothing is guessed - a string that proves no unit leaves the
  record ``unresolved`` - and the record's own fields are never modified.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import config
from .models import clean_text, unique, utc_now_iso

logger = logging.getLogger("enac_it4r.harvester")

#: Version of the snapshot file layout (``data/orgunits.json``).
SNAPSHOT_SCHEMA_VERSION = "1.0"

#: Discover query selecting every OrgUnit of the CRIS.
ORGUNIT_QUERY = {"f.entityType": "orgunit,equals"}

#: Normalized query columns of one unit, and the fields :func:`diff_snapshots`
#: compares: the ones a stored snapshot and a refreshed one both carry.
UNIT_FIELDS = (
    "uuid",
    "handle",
    "name_primary",
    "name_en",
    "acronym",
    "unit_type",
    "active",
    "closure_date",
    "unit_code",
    "infoscience_code",
    "legacy_id",
    "url",
    "director",
    "parent_uuid",
    "parent_acronym",
    "faculty",
    "institute",
    "org_level",
    "depth",
    "path",
)

#: What a snapshot serializes for one unit: the query columns a registry
#: lookup, a diff and the dashboard actually read, plus ``parent_unresolved``,
#: the one derived flag ``counts`` still audits. The rest of what
#: :func:`parse_unit` extracts - the published ancestor chain, the reported
#: parent, ``cris.sourceId``, ``cf``, the raw CRIS flags (``in_archive``,
#: ``discoverable``, ``withdrawn``) and both timestamps - is build-time only:
#: it feeds :func:`resolve_hierarchy` and never reaches ``data/orgunits.json``.
#: ``raw_metadata`` is appended when the snapshot is built with it.
SNAPSHOT_UNIT_FIELDS = (
    "uuid",
    "handle",
    "name_primary",
    "name_en",
    "titles",
    "acronym",
    "unit_type",
    "active",
    "closure_date",
    "unit_code",
    "infoscience_code",
    "legacy_id",
    "url",
    "director",
    "parent_uuid",
    "parent_acronym",
    "faculty",
    "institute",
    "org_level",
    "depth",
    "path",
    "parent_unresolved",
)

#: Fields that own a diff category of their own (see :func:`diff_snapshots`).
_DIFF_OWNED_FIELDS = frozenset(
    {"name_primary", "name_en", "acronym", "parent_uuid", "parent_acronym", "active"}
)

#: Match methods, most authoritative first: the CRIS link of an Infoscience or
#: merged row, an exact name/acronym, a hyphenated code, a segment of a
#: free-text affiliation. ``unmapped`` means "nothing proved a unit".
MATCH_LINKED = "linked_infoscience"
MATCH_EXACT = "exact"
MATCH_HYPHEN = "hyphen"
MATCH_SEGMENT = "segment"
MATCH_UNMAPPED = "unmapped"

MATCH_PRIORITY = (
    MATCH_LINKED,
    MATCH_EXACT,
    MATCH_HYPHEN,
    MATCH_SEGMENT,
)

#: How far a record got: mapped to a unit, only to the EPFL root (no unit), or
#: to nothing at all.
STATUS_MAPPED = "mapped"
STATUS_EPFL_ONLY = "epfl_only"
STATUS_UNRESOLVED = "unresolved"
MATCH_STATUSES = (STATUS_MAPPED, STATUS_EPFL_ONLY, STATUS_UNRESOLVED)

#: Acronyms up to this length are ordinary words in free text ("IC", "IA", "SB"),
#: so they only match when the string repeats the CRIS' own upper case.
SHORT_ACRONYM_LENGTH = 2

#: The hierarchy root: it answers "is this record EPFL's", never a unit.
EPFL_ACRONYM = "EPFL"

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
_WS_RE = re.compile(r"\s+")
_PAREN_RE = re.compile(r"\(([^()]*)\)")
_SEGMENT_RE = re.compile(r"[,;/\u00b7]")
_EPFL_WORD_RE = re.compile(r"\bepfl\b")


class OrgUnitFetchError(RuntimeError):
    """The OrgUnit discover endpoint could not be read to the last page."""


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
def normalize_key(value: Any) -> str:
    """Comparison key: accents folded, case, spacing and trailing ``.,;`` ignored.

    ``"Laboratory …, Switzerland."`` and ``"  laboratory … , SWITZERLAND  "``
    are one key, so a match never depends on the punctuation a repository
    happened to append, and a displayed list can drop exact repeats.
    """
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return _WS_RE.sub(" ", text).strip().rstrip(".,;").strip().casefold()


def _segments(text: str) -> List[str]:
    """Clean parts of one published string: ``(…)`` tokens and delimited segments."""
    parts = [token.strip() for token in _PAREN_RE.findall(text)]
    parts += [part.strip() for part in _SEGMENT_RE.split(text)]
    return [part for part in parts if part]


def _is_root(unit: Dict[str, Any]) -> bool:
    """True for the level-1 entities (EPFL itself), which are not units.

    ``epfl.orgUnit.level`` is the CRIS' own marker; two entities carry level 1
    (EPFL and the ``EHE`` structural placeholder), and a record matched to one
    of them has no unit - it is ``epfl_only``, not mapped.
    """
    return unit.get("org_level") == 1


def _level(unit: Dict[str, Any]) -> int:
    """Depth rank of a unit for the "deepest spelling wins" rule."""
    return int(unit.get("org_level") or 0)


def _entries(metadata: Dict[str, Any], key: str) -> List[Any]:
    """Raw DSpace metadata entries of one field, whatever its JSON shape."""
    raw = metadata.get(key)
    if raw is None:
        return []
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return raw
    return [raw]


def _values(metadata: Dict[str, Any], key: str) -> List[str]:
    """Non-placeholder values of one field, in source order.

    ``clean_text()`` drops ``#PLACEHOLDER_PARENT_METADATA_VALUE#``, so the CRIS
    sentinel can never reach a column of the snapshot.
    """
    values: List[str] = []
    for entry in _entries(metadata, key):
        value = entry.get("value") if isinstance(entry, dict) else entry
        text = clean_text(value)
        if text:
            values.append(text)
    return values


def _first(metadata: Dict[str, Any], key: str) -> str:
    values = _values(metadata, key)
    return values[0] if values else ""


def _english_title(metadata: Dict[str, Any]) -> str:
    """``dc.title`` tagged ``language: en``, else the first published title."""
    fallback = ""
    for entry in _entries(metadata, "dc.title"):
        if not isinstance(entry, dict):
            continue
        text = clean_text(entry.get("value"))
        if not text:
            continue
        if str(entry.get("language") or "").casefold().startswith("en"):
            return text
        fallback = fallback or text
    return fallback


def _titles(metadata: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every localized ``dc.title`` value, kept verbatim as provenance."""
    titles: List[Dict[str, Any]] = []
    for entry in _entries(metadata, "dc.title"):
        if not isinstance(entry, dict):
            continue
        text = clean_text(entry.get("value"))
        if text:
            titles.append({"value": text, "language": entry.get("language")})
    return titles


# ---------------------------------------------------------------------------
# Parsing one OrgUnit
# ---------------------------------------------------------------------------
def parse_unit(obj: Dict[str, Any], include_raw: bool = False) -> Dict[str, Any]:
    """Map one OrgUnit ``indexableObject`` onto the registry unit shape.

    Absent metadata stays ``None``/``[]`` and is never back-filled.
    ``include_raw`` embeds the complete metadata dict for offline audits; what
    is build-time only is dropped again by :func:`_snapshot_unit`.
    """
    metadata = obj.get("metadata") or {}
    uuid = clean_text(obj.get("uuid") or obj.get("id"))

    parents = metadata.get("organization.parentOrganization")
    if isinstance(parents, dict):
        parents = [parents]
    parent_entry = parents[0] if isinstance(parents, list) and parents else {}
    if not isinstance(parent_entry, dict):
        parent_entry = {}
    reported_parent = {
        "acronym": clean_text(parent_entry.get("value")) or None,
        "authority": clean_text(parent_entry.get("authority")) or None,
    }

    active_raw = _first(metadata, "epfl.orgUnit.active").casefold()
    active: Optional[bool] = None
    if active_raw == "true":
        active = True
    elif active_raw == "false":
        active = False

    level_raw = _first(metadata, "epfl.orgUnit.level")
    unit = {
        "uuid": uuid,
        "handle": clean_text(obj.get("handle")) or None,
        "name_primary": clean_text(obj.get("name")) or None,
        "name_en": _english_title(metadata) or None,
        "acronym": _first(metadata, "oairecerif.acronym") or None,
        "unit_type": _first(metadata, "dc.type") or None,
        "active": active,
        "closure_date": (
            _first(metadata, "epfl.orgUnit.closure")
            or _first(metadata, "organization.closingDate")
            or None
        ),
        "unit_code": _first(metadata, "epfl.unit.code") or None,
        "infoscience_code": _first(metadata, "epfl.unit.infoscienceCode") or None,
        "legacy_id": _first(metadata, "cris.legacyId") or None,
        "url": _first(metadata, "oairecerif.identifier.url") or None,
        "director": unique(_values(metadata, "crisou.director")),
        "parent_uuid": None,
        "parent_acronym": reported_parent["acronym"],
        "faculty": None,
        "institute": None,
        "org_level": int(level_raw) if level_raw.isdigit() else None,
        "depth": None,
        "path": [],
        # -- provenance ----------------------------------------------------
        "titles": _titles(metadata),
        "ancestors": _values(metadata, "cris.virtual.parent-organization"),
        "parent_reported": reported_parent if parent_entry else None,
        "parent_unresolved": False,
        "source_id": _first(metadata, "cris.sourceId") or None,
        "cf": _first(metadata, "epfl.orgUnit.cf") or None,
        "in_archive": obj.get("inArchive"),
        "discoverable": obj.get("discoverable"),
        "withdrawn": obj.get("withdrawn"),
    }
    if include_raw:
        unit["raw_metadata"] = metadata
    return unit


# ---------------------------------------------------------------------------
# Hierarchy resolution
# ---------------------------------------------------------------------------
def _unique_index(units: Iterable[Dict[str, Any]], field: str) -> Dict[str, Dict[str, Any]]:
    """``normalize_key(value) -> unit`` for values that identify one unit only."""
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for unit in units:
        value = unit.get(field)
        key = normalize_key(value) if value else ""
        if key:
            buckets.setdefault(key, []).append(unit)
    return {key: group[0] for key, group in buckets.items() if len(group) == 1}


def _ancestor_chain(
    unit: Dict[str, Any],
    by_uuid: Dict[str, Dict[str, Any]],
    by_acronym: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Ancestors of one unit, nearest first, following ``parent_uuid`` only.

    An unresolved direct parent (no UUID authority, or an authority that is not
    in the registry) leaves the chain to the explicitly published
    ``cris.virtual.parent-organization`` acronyms - the CRIS lists there the
    ancestors *above* the parent, without the parent itself, so nothing is
    invented and the missing level simply does not appear.
    """
    chain = [unit]
    seen = {unit["uuid"]}
    parent = by_uuid.get(str(unit.get("parent_uuid") or ""))
    while parent is not None and parent["uuid"] not in seen:
        chain.append(parent)
        seen.add(parent["uuid"])
        parent = by_uuid.get(str(parent.get("parent_uuid") or ""))
    if len(chain) == 1 and unit.get("parent_unresolved"):
        for acronym in unit.get("ancestors") or []:
            node = by_acronym.get(normalize_key(acronym))
            if node is not None and node["uuid"] not in seen:
                chain.append(node)
                seen.add(node["uuid"])
    return chain


def resolve_hierarchy(units: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Fill ``parent_uuid``, ``faculty``, ``institute``, ``path`` and ``depth``.

    ``epfl.orgUnit.level`` is the CRIS' own depth marker: 1 is EPFL itself, 2 a
    school/faculty/college/vice-presidency, 3 an institute/section/service, 4 a
    laboratory/group/centre/platform and 5 a sub-group. ``faculty`` is the
    level-2 ancestor (or the unit itself), falling back to the outermost
    ancestor; ``institute`` is the level-3 ancestor (or the unit itself).
    """
    by_uuid = {unit["uuid"]: unit for unit in units if unit.get("uuid")}
    by_acronym = _unique_index(units, "acronym")

    for unit in units:
        authority = str((unit.get("parent_reported") or {}).get("authority") or "")
        parent = by_uuid.get(authority) if _UUID_RE.match(authority) else None
        unit["parent_uuid"] = parent["uuid"] if parent else None
        if parent is not None:
            unit["parent_acronym"] = parent.get("acronym") or unit.get("parent_acronym")
            unit["parent_unresolved"] = False
        else:
            # A parent was reported but cannot be resolved: say so instead of
            # guessing a level-2/3 ancestor.
            unit["parent_unresolved"] = bool(unit.get("parent_reported"))

    for unit in units:
        chain = _ancestor_chain(unit, by_uuid, by_acronym)
        unit["path"] = [node.get("acronym") or node["uuid"] for node in reversed(chain)]
        unit["depth"] = len(chain) - 1
        unit["faculty"] = _level_acronym(chain, 2) or chain[-1].get("acronym")
        unit["institute"] = _level_acronym(chain, 3)
    return units


def _level_acronym(chain: List[Dict[str, Any]], level: int) -> Optional[str]:
    """Acronym of the nearest ancestor-or-self published at ``level``."""
    for node in chain:
        if node.get("org_level") == level:
            return node.get("acronym")
    return None


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------
#: Columns whose absence is counted in ``counts.missing``.
COUNTED_MISSING_FIELDS = (
    "unit_type",
    "unit_code",
    "infoscience_code",
    "legacy_id",
    "url",
    "org_level",
    "director",
    "parent_uuid",
)


def summarize_units(units: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Counts that make the edge cases of one snapshot auditable at a glance."""
    rows = list(units)
    active = Counter(
        "unknown" if row.get("active") is None else str(bool(row["active"])).lower()
        for row in rows
    )
    return {
        "by_type": dict(
            sorted(Counter(row.get("unit_type") or "unknown" for row in rows).items())
        ),
        "active": {
            "true": active["true"],
            "false": active["false"],
            "unknown": active["unknown"],
        },
        "missing": {
            field: sum(1 for row in rows if not row.get(field))
            for field in COUNTED_MISSING_FIELDS
        },
        "unresolved_parents": sum(1 for row in rows if row.get("parent_unresolved")),
        "roots": sum(1 for row in rows if not row.get("parent_uuid")),
    }


def _snapshot_unit(unit: Dict[str, Any]) -> Dict[str, Any]:
    """One unit as the snapshot serializes it: :data:`SNAPSHOT_UNIT_FIELDS` only.

    ``raw_metadata`` is kept when it was embedded: that is the opt-in audit
    shape :func:`extract_objects` re-ingests.
    """
    slim = {field: unit.get(field) for field in SNAPSHOT_UNIT_FIELDS}
    if "raw_metadata" in unit:
        slim["raw_metadata"] = unit["raw_metadata"]
    return slim


def build_snapshot(
    objects: Iterable[Dict[str, Any]],
    include_raw: bool = False,
    pages: Optional[int] = None,
    source: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Turn raw OrgUnit ``indexableObject`` dicts into one versioned snapshot."""
    units = [parse_unit(obj, include_raw=include_raw) for obj in objects]
    units = [unit for unit in units if unit.get("uuid")]
    resolve_hierarchy(units)
    # Sorted by UUID so rebuilding an unchanged registry rewrites nothing else,
    # and slimmed to the columns a snapshot is read for: the hierarchy is
    # resolved and the build-time provenance has served its purpose.
    units = [_snapshot_unit(unit) for unit in sorted(units, key=lambda unit: unit["uuid"])]

    source_info = dict(source or {})
    source_info.setdefault("url", config.INFOSCIENCE_SEARCH_URL)
    source_info["query"] = dict(ORGUNIT_QUERY)
    source_info["page_size"] = config.ORGUNIT_PAGE_SIZE
    source_info["pages"] = pages
    source_info["raw_metadata"] = include_raw
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "source": source_info,
        "total_units": len(units),
        "counts": summarize_units(units),
        "units": units,
    }


def write_snapshot(payload: Dict[str, Any], path: Optional[Path] = None) -> Path:
    """Write the snapshot through a temp file plus ``os.replace``.

    One minified JSON document with UTF-8 text and LF endings: the seed ships
    inside the packaged executable, so it carries no indentation.
    """
    target = Path(path or config.ORGUNIT_SNAPSHOT_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
        newline="\n",
    )
    os.replace(temporary, target)
    logger.info(
        "OrgUnit registry snapshot written: %s (%d units)",
        target.name,
        payload.get("total_units", 0),
    )
    return target


def snapshot_candidates(path: Optional[Path] = None) -> List[Path]:
    """Snapshot files in load order: the local override, then the bundled seed.

    An explicit ``path`` stands alone, so a caller - and every test - can pin
    one exact file without the seed answering in its place.
    """
    if path is not None:
        return [Path(path)]
    return [Path(config.ORGUNIT_SNAPSHOT_PATH), Path(config.ORGUNIT_SEED_PATH)]


def _read_snapshot(target: Path) -> Optional[Dict[str, Any]]:
    """Parse one snapshot file (``None`` when it is absent or unusable)."""
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("units"), list):
        return None
    return payload


def _snapshot_files(path: Optional[Path] = None) -> Iterable[Tuple[Path, int]]:
    """Candidate snapshot files that exist, with their mtime, in load order."""
    for candidate in snapshot_candidates(path):
        try:
            yield candidate, candidate.stat().st_mtime_ns
        except OSError:
            continue


def load_snapshot(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """First usable snapshot: ``data/orgunits.json``, else the bundled seed.

    ``None`` only when neither file exists or parses - the caller then maps no
    record at all (everything stays ``unmapped``) instead of failing.
    """
    for target, _stamp in _snapshot_files(path):
        payload = _read_snapshot(target)
        if payload is not None:
            return payload
    return None


# ---------------------------------------------------------------------------
# Update & diff
# ---------------------------------------------------------------------------
def _unit_ref(unit: Dict[str, Any]) -> Dict[str, Any]:
    """Compact identity of one unit inside a diff report."""
    return {
        "uuid": unit.get("uuid"),
        "acronym": unit.get("acronym"),
        "name_en": unit.get("name_en"),
    }


def _change(unit: Dict[str, Any], before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    return {"unit": _unit_ref(unit), "before": before, "after": after}


def diff_snapshots(
    previous: Dict[str, Any], current: Dict[str, Any], samples: int = 5
) -> Dict[str, Any]:
    """Compare two snapshots unit by unit and report only what moved.

    Categories: ``added``, ``removed``, ``renamed`` (name/acronym),
    ``reparented`` (parent UUID or acronym), ``status_changed`` (``active``) and
    ``metadata_modified`` (any other query column).
    """
    old_units = {
        unit["uuid"]: unit for unit in previous.get("units") or [] if unit.get("uuid")
    }
    new_units = {
        unit["uuid"]: unit for unit in current.get("units") or [] if unit.get("uuid")
    }

    renamed: List[Dict[str, Any]] = []
    reparented: List[Dict[str, Any]] = []
    status_changed: List[Dict[str, Any]] = []
    metadata_modified: List[Dict[str, Any]] = []

    for uuid, fresh in new_units.items():
        old = old_units.get(uuid)
        if old is None:
            continue
        name_changes = {
            field: (old.get(field), fresh.get(field))
            for field in ("name_primary", "name_en", "acronym")
            if old.get(field) != fresh.get(field)
        }
        if name_changes:
            renamed.append(
                _change(
                    fresh,
                    {field: pair[0] for field, pair in name_changes.items()},
                    {field: pair[1] for field, pair in name_changes.items()},
                )
            )
        parent_before = {
            "parent_uuid": old.get("parent_uuid"),
            "parent_acronym": old.get("parent_acronym"),
        }
        parent_after = {
            "parent_uuid": fresh.get("parent_uuid"),
            "parent_acronym": fresh.get("parent_acronym"),
        }
        if parent_before != parent_after:
            reparented.append(_change(fresh, parent_before, parent_after))
        if old.get("active") != fresh.get("active"):
            status_changed.append(
                _change(
                    fresh,
                    {"active": old.get("active")},
                    {"active": fresh.get("active")},
                )
            )
        changed_fields = [
            field
            for field in UNIT_FIELDS
            if field not in _DIFF_OWNED_FIELDS and old.get(field) != fresh.get(field)
        ]
        if changed_fields:
            metadata_modified.append(
                _change(
                    fresh,
                    {field: old.get(field) for field in changed_fields},
                    {field: fresh.get(field) for field in changed_fields},
                )
            )

    def _presence(unit: Dict[str, Any]) -> Dict[str, Any]:
        return {
            **_unit_ref(unit),
            "unit_type": unit.get("unit_type"),
            "active": unit.get("active"),
            "parent_acronym": unit.get("parent_acronym"),
        }

    categories = {
        "added": [_presence(unit) for unit in new_units.values() if unit["uuid"] not in old_units],
        "removed": [_presence(unit) for unit in old_units.values() if unit["uuid"] not in new_units],
        "renamed": renamed,
        "reparented": reparented,
        "status_changed": status_changed,
        "metadata_modified": metadata_modified,
    }
    return {
        "generated_at": current.get("generated_at"),
        "previous_generated_at": previous.get("generated_at"),
        "total_units": {
            "before": previous.get("total_units", len(old_units)),
            "after": current.get("total_units", len(new_units)),
        },
        "counts": {name: len(items) for name, items in categories.items()},
        "changes": {name: items[:samples] for name, items in categories.items()},
    }


# ---------------------------------------------------------------------------
# Record matching
# ---------------------------------------------------------------------------
#: Record fields scanned for a unit: the affiliation strings a repository (or
#: the CRIS behind an Infoscience record) publishes. Nothing else is read.
_TEXT_FIELDS = ("affiliations", "parent_orgs")


def _match_entry(unit: Dict[str, Any], method: str) -> Dict[str, Any]:
    """What the UI and the exports need to know about one matched unit."""
    return {
        "uuid": unit.get("uuid"),
        "acronym": unit.get("acronym"),
        "name": unit.get("name_en") or unit.get("name_primary"),
        "unit_type": unit.get("unit_type"),
        "active": unit.get("active"),
        "faculty": unit.get("faculty"),
        "institute": unit.get("institute"),
        "path": list(unit.get("path") or []),
        "match_method": method,
    }


def _record_strings(record: Dict[str, Any], fields: Iterable[str]) -> List[str]:
    """Every non-empty string of the named record fields (lists flattened)."""
    values: List[str] = []
    for field in fields:
        raw = record.get(field)
        if isinstance(raw, str):
            values.append(raw)
        elif isinstance(raw, list):
            values.extend(item for item in raw if isinstance(item, str))
    return [text for text in values if text.strip()]


class OrgUnitRegistry:
    """Read-only view of one snapshot: unit indexes and record matching."""

    def __init__(
        self,
        units: Iterable[Dict[str, Any]],
        generated_at: str = "",
        source: Optional[Dict[str, Any]] = None,
        counts: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.units = list(units)
        self.generated_at = generated_at or ""
        self.source = source or {}
        self.counts = counts or {}
        self._by_name = self._name_index()
        self._by_acronym = _unique_index(self.units, "acronym")
        self._by_uuid = {
            normalize_key(unit.get("uuid")): unit
            for unit in self.units
            if unit.get("uuid")
        }
        self._roots = {unit["uuid"] for unit in self.units if _is_root(unit)}
        self._root = self._by_acronym.get(normalize_key(EPFL_ACRONYM))

    # -- construction ------------------------------------------------------
    @classmethod
    def from_snapshot(cls, payload: Dict[str, Any]) -> "OrgUnitRegistry":
        return cls(
            payload.get("units") or [],
            payload.get("generated_at") or "",
            payload.get("source") or {},
            payload.get("counts") or {},
        )

    def summary(self) -> Dict[str, Any]:
        """Registry metadata for the dashboard (never the units themselves)."""
        return {
            "generated_at": self.generated_at,
            "units": len(self.units),
            "source": self.source,
            "counts": self.counts,
        }

    # -- indexes -----------------------------------------------------------
    def _name_index(self) -> Dict[str, Dict[str, Any]]:
        """Canonical names (every localized title included), unique values only."""
        buckets: Dict[str, List[Dict[str, Any]]] = {}
        for unit in self.units:
            names = [unit.get("name_en"), unit.get("name_primary")]
            names += [
                entry.get("value")
                for entry in unit.get("titles") or []
                if isinstance(entry, dict)
            ]
            for name in names:
                key = normalize_key(name) if name else ""
                if key and unit not in buckets.setdefault(key, []):
                    buckets[key].append(unit)
        return {key: group[0] for key, group in buckets.items() if len(group) == 1}

    # -- matching ----------------------------------------------------------
    def _lookup(self, text: str) -> Tuple[Optional[Dict[str, Any]], str]:
        """Exact match first, hyphen match second: what one clean token proves.

        Exact means the string is a unit's acronym, canonical name or UUID,
        **unique** across the registry. The hyphen match reads a hyphenated
        code (`EPFL-ENAC-IIC-LSMS`): the longest right-hand part that is a
        registry acronym wins, so the lab beats its institute.
        """
        key = normalize_key(text)
        if not key:
            return None, MATCH_UNMAPPED
        unit = self._by_acronym.get(key)
        if unit is not None and self._acronym_allowed(text, unit):
            return unit, MATCH_EXACT
        unit = self._by_name.get(key) or self._by_uuid.get(key)
        if unit is not None:
            return unit, MATCH_EXACT
        unit = self._hyphen(text)
        if unit is not None:
            return unit, MATCH_HYPHEN
        return None, MATCH_UNMAPPED

    def _hyphen(self, text: str) -> Optional[Dict[str, Any]]:
        """Longest registered acronym a hyphenated code ends with, if any."""
        tokens = str(text or "").split("-")
        for start in range(1, len(tokens)):
            suffix = "-".join(tokens[start:]).strip()
            unit = self._by_acronym.get(normalize_key(suffix))
            if unit is not None and self._acronym_allowed(suffix, unit):
                return unit
        return None

    def _resolve(self, text: str) -> Optional[Tuple[Dict[str, Any], str]]:
        """One published string: the whole string, then its segments, then plain EPFL.

        The segments are the ``(…)`` tokens and the parts split on ``,``, ``;``,
        ``/`` and ``·``; each goes through :meth:`_lookup` and the deepest real
        unit wins - the level-1 root is not a unit and never outranks one. A
        bare ``\\bepfl\\b`` mention that names no unit answers with the root,
        which is ``epfl_only`` - never a laboratory. A match
        found in a segment is reported as :data:`MATCH_SEGMENT`, whatever it
        took to read that segment.
        """
        unit, method = self._lookup(text)
        if unit is not None:
            return unit, method
        best: Optional[Dict[str, Any]] = None
        for segment in _segments(text):
            unit, _proof = self._lookup(segment)
            # The root is never a unit: it must not outrank a real one whose
            # own ``org_level`` the CRIS left empty. A bare mention is read
            # below, so ``epfl_only`` is unaffected.
            if unit is None or _is_root(unit):
                continue
            if best is None or _level(unit) > _level(best):
                best = unit
        if best is not None:
            return best, MATCH_SEGMENT
        if self._root is not None and _EPFL_WORD_RE.search(normalize_key(text)):
            return self._root, MATCH_SEGMENT
        return None

    @staticmethod
    def _acronym_allowed(text: str, unit: Dict[str, Any]) -> bool:
        """A one- or two-letter acronym ("IA", "IC", "SB") only matches as written.

        It is an ordinary word in free text otherwise, so it counts only when
        the string repeats the CRIS' own upper case.
        """
        acronym = str(unit.get("acronym") or "")
        if len(acronym) > SHORT_ACRONYM_LENGTH:
            return True
        return str(text or "").strip() == acronym

    def match_record(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """Annotation of one stored record; the record itself is not modified.

        Every published affiliation string runs through :meth:`_resolve`; a
        record that carries an Infoscience source (Infoscience-only or merged)
        keeps its CRIS metadata and is labelled :data:`MATCH_LINKED`. The
        result is ordered by :data:`MATCH_PRIORITY`, then by specificity, so
        ``orgunit_uuid`` is always ``orgunit_matches[0]``. ``match_status``
        says what the record reached: a unit (``mapped``), the EPFL root only
        (``epfl_only``) or nothing at all (``unresolved``, which keeps
        ``match_method = "unmapped"`` and ``orgunit_uuid = None``).
        """
        keys = record.get("source_keys")
        from_infoscience = isinstance(keys, list) and "infoscience" in keys
        best: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}

        for text in _record_strings(record, _TEXT_FIELDS):
            found = self._resolve(text)
            if found is None:
                continue
            unit, method = found
            method = MATCH_LINKED if from_infoscience else method
            rank = (MATCH_PRIORITY.index(method), -int(unit.get("depth") or 0))
            current = best.get(unit["uuid"])
            if current is None or rank < current[:2]:
                best[unit["uuid"]] = (rank[0], rank[1], _match_entry(unit, method))

        entries = [
            item[2]
            for item in sorted(
                best.values(),
                key=lambda item: (item[0], item[1], item[2].get("acronym") or ""),
            )
        ]
        status = STATUS_UNRESOLVED
        if entries:
            # The root alone answers "does this record belong to EPFL", not
            # "which unit": that difference is the whole point of the status.
            status = (
                STATUS_EPFL_ONLY
                if all(entry["uuid"] in self._roots for entry in entries)
                else STATUS_MAPPED
            )
        return {
            "match_method": entries[0]["match_method"] if entries else MATCH_UNMAPPED,
            "match_status": status,
            "orgunit_uuid": entries[0]["uuid"] if entries else None,
            "orgunit_matches": entries,
        }

    def annotate(self, records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Copies of ``records`` carrying the derived match annotation."""
        annotated: List[Dict[str, Any]] = []
        for record in records:
            item = dict(record)
            item.update(self.match_record(record))
            annotated.append(item)
        return annotated


# ---------------------------------------------------------------------------
# Fetch (live) and offline dumps
# ---------------------------------------------------------------------------
def _page_parts(payload: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Any]]:
    """Search page metadata and object list of one discover response."""
    search = (payload.get("_embedded") or {}).get("searchResult") or {}
    return search.get("page") or {}, (search.get("_embedded") or {}).get("objects") or []


def extract_objects(raw: Any) -> List[Dict[str, Any]]:
    """OrgUnit ``indexableObject`` dicts out of a dump of any known shape.

    Accepts one discover page payload, a list of search-result entries (the
    shape ``cris inspection/all_orgunits_raw.json`` has), a list of
    ``indexableObject`` dicts, or a snapshot built with ``raw_metadata``.
    """
    if isinstance(raw, dict) and isinstance(raw.get("units"), list):
        rebuilt = [
            {"uuid": unit.get("uuid"), "metadata": unit.get("raw_metadata")}
            for unit in raw["units"]
            if isinstance(unit, dict) and isinstance(unit.get("raw_metadata"), dict)
        ]
        if not rebuilt:
            raise ValueError(
                "this snapshot carries no raw_metadata: rebuild it from a raw dump "
                "with --orgunits-raw, or fetch it live"
            )
        return rebuilt

    entries = raw
    if isinstance(raw, dict):
        entries = raw.get("objects") if isinstance(raw.get("objects"), list) else None
        if entries is None:
            entries = _page_parts(raw)[1]
    if not isinstance(entries, list):
        raise ValueError("unsupported OrgUnit dump shape")

    objects: List[Dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        embedded = entry.get("_embedded")
        indexable = (
            embedded.get("indexableObject") if isinstance(embedded, dict) else None
        )
        if isinstance(indexable, dict):
            objects.append(indexable)
        elif isinstance(entry.get("metadata"), dict):
            objects.append(entry)
    if not objects:
        raise ValueError("no OrgUnit metadata found in the dump")
    return objects


def load_orgunit_objects(path: Path) -> List[Dict[str, Any]]:
    """Read a local JSON dump of OrgUnits (the offline path of the registry)."""
    return extract_objects(json.loads(Path(path).read_text(encoding="utf-8")))


def _fetch_page(
    session: Any, params: Dict[str, Any], page: int, request_page: Any
) -> Dict[str, Any]:
    """One page with retries; ``OrgUnitFetchError`` when it stays unreadable."""
    last_error = ""
    for attempt in range(1, config.ORGUNIT_FETCH_RETRIES + 1):
        payload, info = request_page(session, params, page)
        if payload is not None:
            return payload
        last_error = str(info.get("error") or "unknown failure")
        if attempt < config.ORGUNIT_FETCH_RETRIES:
            pause = config.ORGUNIT_FETCH_RETRY_PAUSE * attempt
            retry_after = int(info.get("retry_after") or 0)
            if retry_after > pause:
                pause = retry_after
            logger.warning(
                "OrgUnits: page %d attempt %d failed (%s) - retrying in %.0fs",
                page,
                attempt,
                last_error,
                pause,
            )
            time.sleep(pause)
    raise OrgUnitFetchError(
        f"page {page} unreadable after {config.ORGUNIT_FETCH_RETRIES} attempts: "
        f"{last_error}"
    )


def fetch_orgunit_objects(max_pages: Optional[int] = None) -> Dict[str, Any]:
    """Read every OrgUnit page of the Infoscience discover endpoint.

    ``page.totalPages`` drives the walk (never a hard-coded page count), the
    transport is the one the Infoscience scraper validated (requests, AWS WAF
    CAPTCHA replay through curl, HTTP 429 fail-fast) and the pacing between
    pages is the same CloudFront guard as a harvest.
    """
    import requests

    from .scrapers.infoscience import request_search_page

    objects: List[Dict[str, Any]] = []
    total: Optional[int] = None
    pages = 0
    page = 0
    with requests.Session() as session:
        session.headers.update(config.REQUEST_HEADERS)
        while max_pages is None or page < max_pages:
            params = dict(ORGUNIT_QUERY)
            params.update({"size": config.ORGUNIT_PAGE_SIZE, "page": page})
            payload = _fetch_page(session, params, page, request_search_page)
            page_info, entries = _page_parts(payload)
            if isinstance(page_info.get("totalElements"), int):
                total = page_info["totalElements"]
            pages += 1
            parsed = 0
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                indexable = (entry.get("_embedded") or {}).get("indexableObject")
                if isinstance(indexable, dict):
                    objects.append(indexable)
                    parsed += 1
            logger.info(
                "OrgUnits: page %d -> %d units (total %s, pages %s)",
                page,
                parsed,
                total if total is not None else "n/a",
                page_info.get("totalPages"),
            )
            total_pages = page_info.get("totalPages")
            if not entries or parsed == 0:
                break
            if isinstance(total_pages, int) and page + 1 >= total_pages:
                break
            time.sleep(config.ORGUNIT_DELAY_SECONDS)
            page += 1
    return {"objects": objects, "pages": pages, "total": total}


# ---------------------------------------------------------------------------
# Process-wide registry cache
# ---------------------------------------------------------------------------
#: One ``(path, mtime, registry)`` tuple, rebound atomically under the lock so
#: concurrent HTTP threads never see a half-updated cache.
_REGISTRY_CACHE: Optional[Tuple[str, int, "OrgUnitRegistry"]] = None
_REGISTRY_LOCK = threading.Lock()


def get_registry(path: Optional[Path] = None) -> Optional["OrgUnitRegistry"]:
    """Registry of the snapshot on disk, rebuilt whenever the file changes.

    Resolution follows :func:`snapshot_candidates`: the local
    ``data/orgunits.json`` override first, the bundled seed snapshot second,
    and ``None`` when neither file yields a usable snapshot.
    """
    global _REGISTRY_CACHE
    for target, stamp in _snapshot_files(path):
        with _REGISTRY_LOCK:
            cached = _REGISTRY_CACHE
            if cached is not None and cached[:2] == (str(target), stamp):
                return cached[2]
            payload = _read_snapshot(target)
            if payload is None:
                continue
            registry = OrgUnitRegistry.from_snapshot(payload)
            _REGISTRY_CACHE = (str(target), stamp, registry)
            return registry
    return None


"""Reconciliation of the local SQLite store: source partition and overlap audit.

SQLite is the single source of truth: every function here reads the rows
returned by ``Storage.load_records()`` and nothing else, so the numbers below
are exactly the numbers the dashboard and the JSON mirror show.

The partition is exact and closed::

    stored_total      = zenodo_only + infoscience_only + merged_both + other_or_unknown
    zenodo_total      = zenodo_only + merged_both
    infoscience_total = infoscience_only + merged_both

The overlap audit answers the narrower question "how many stored rows exist in
both repositories?". Only an identical normalized DOI proves that, because a
DOI is the only identity the harvester merges on. A Zenodo concept/version DOI
pair or a bare title+year collision is reported as an *unverified* candidate:
those rows stay separate and an audit never merges them.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .models import SOURCE_BUCKETS, source_bucket

#: Zenodo mints ``10.5281/zenodo.<id>`` both for a version (its own record id)
#: and for the record series (the concept record id); the two ids differ.
ZENODO_DOI_RE = re.compile(r"^10\.5281/zenodo\.(\d+)$")


def source_partition(records: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """Partition stored rows by provenance; ``stored_total`` is their count."""
    counts: Counter = Counter()
    total = 0
    for record in records:
        counts[source_bucket(record)] += 1
        total += 1
    partition = {"stored_total": total}
    for bucket in SOURCE_BUCKETS:
        partition[bucket] = counts[bucket]
    partition["zenodo_total"] = counts["zenodo_only"] + counts["merged_both"]
    partition["infoscience_total"] = (
        counts["infoscience_only"] + counts["merged_both"]
    )
    return partition


def _title_year(record: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """Comparison key of a work: folded title plus its four-digit year."""
    title = " ".join(str(record.get("title") or "").split()).casefold()
    year = str(record.get("publication_date") or "")[:4]
    return (title, year) if title and year.isdigit() else None


def _zenodo_record_id(doi: Any) -> str:
    """Zenodo record number of a ``10.5281/zenodo.<n>`` DOI, else empty."""
    match = ZENODO_DOI_RE.match(str(doi or ""))
    return match.group(1) if match else ""


def _sample(record: Dict[str, Any], reason: str = "") -> Dict[str, Any]:
    """Compact description of one stored row for a diagnostic report."""
    sample = {
        "canonical_id": record.get("canonical_id", ""),
        "doi": record.get("doi", ""),
        "title": record.get("title", ""),
        "publication_date": record.get("publication_date", ""),
        "url": record.get("url", ""),
        "source_keys": list(record.get("source_keys") or []),
    }
    if reason:
        sample["reason"] = reason
    return sample


def overlap_report(
    records: Iterable[Dict[str, Any]], samples: int = 2
) -> Dict[str, Any]:
    """Audit how Zenodo and Infoscience overlap inside the stored rows.

    Four independent tests run on the rows themselves: (a) an identical
    normalized DOI, (b) two Zenodo DOIs of one work - a concept DOI held by
    Infoscience against the version DOI Zenodo minted - corroborated by title
    and year, (c) one Infoscience handle/URI stored twice, and (d) a bare
    title+year collision. Only (a) is proof: (b) and (d) are unverified
    candidates, reported so a human can confirm them, never merged here.
    """
    rows = list(records)
    partition = source_partition(rows)
    exclusive = {
        "zenodo_only": [r for r in rows if source_bucket(r) == "zenodo_only"],
        "infoscience_only": [
            r for r in rows if source_bucket(r) == "infoscience_only"
        ],
    }

    zenodo_by_doi = {
        r.get("doi"): r for r in exclusive["zenodo_only"] if r.get("doi")
    }
    zenodo_by_work: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for record in exclusive["zenodo_only"]:
        key = _title_year(record)
        if key:
            zenodo_by_work[key].append(record)

    exact_doi: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    concept_version: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    title_year: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    reasons: Dict[str, Dict[str, str]] = {"zenodo_only": {}, "infoscience_only": {}}

    def mark(side: str, record: Dict[str, Any], reason: str) -> None:
        reasons[side].setdefault(str(record.get("canonical_id") or ""), reason)

    for record in exclusive["infoscience_only"]:
        twin = zenodo_by_doi.get(record.get("doi") or "")
        if twin is not None:
            exact_doi.append((record, twin))
            mark("infoscience_only", record, "exact_doi")
            mark("zenodo_only", twin, "exact_doi")
            continue
        key = _title_year(record)
        for candidate in zenodo_by_work[key] if key else []:
            infoscience_id = _zenodo_record_id(record.get("doi"))
            zenodo_id = _zenodo_record_id(candidate.get("doi"))
            if infoscience_id and zenodo_id and infoscience_id != zenodo_id:
                concept_version.append((record, candidate))
                mark("infoscience_only", record, "concept_version_doi")
                mark("zenodo_only", candidate, "concept_version_doi")
            else:
                title_year.append((record, candidate))
                mark("infoscience_only", record, "title_year")
                mark("zenodo_only", candidate, "title_year")

    # A Zenodo row never carries an Infoscience handle, so a handle can only
    # collide with a second row of the same Infoscience record (one keyed by
    # its DOI, one by its handle: a duplicate the DOI key could not collapse).
    by_url: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for record in rows:
        url = str(record.get("url") or "").strip().rstrip("/").casefold()
        if url:
            by_url[url].append(record)
    handle_uri = [group for group in by_url.values() if len(group) > 1]

    def reason_of(side: str, record: Dict[str, Any]) -> str:
        reason = reasons[side].get(str(record.get("canonical_id") or ""))
        if reason:
            return reason
        return "missing_doi" if not record.get("doi") else "unique_to_repository"

    exclusive_detail: Dict[str, Dict[str, Any]] = {}
    for side, side_rows in exclusive.items():
        buckets = Counter(reason_of(side, record) for record in side_rows)
        chosen: List[Dict[str, Any]] = []
        for reason, _ in buckets.most_common():
            picked = [r for r in side_rows if reason_of(side, r) == reason]
            chosen.extend(_sample(record, reason) for record in picked[:samples])
        exclusive_detail[side] = {
            "count": len(side_rows),
            "reasons": dict(buckets.most_common()),
            "samples": chosen,
        }

    def pairs(items: List[Tuple[Dict[str, Any], Dict[str, Any]]]) -> Dict[str, Any]:
        return {
            "count": len(items),
            "samples": [
                {"infoscience_only": _sample(record), "zenodo_only": _sample(twin)}
                for record, twin in items[:samples]
            ],
        }

    return {
        "partition": partition,
        "overlap": {
            "exact_doi": pairs(exact_doi),
            "concept_version_doi": pairs(concept_version),
            "handle_uri": {
                "count": len(handle_uri),
                "samples": [
                    [_sample(record) for record in group[:samples]]
                    for group in handle_uri[:samples]
                ],
            },
            "title_year": pairs(title_year),
        },
        "unverified_overlap_candidates": len(concept_version) + len(title_year),
        "exclusive": exclusive_detail,
    }

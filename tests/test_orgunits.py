"""Tests for the local EPFL OrgUnit registry (``backend/orgunits.py``).

Pinned here: nothing is invented (the CRIS sentinel is stripped, absent metadata
stays empty), the tree follows the CRIS authorities and flags what it cannot
resolve, the snapshot round-trips and diffs into six categories, a record is
mapped by the strict pipeline of §5.4 only, and the committed seed in
``assets/seed/orgunits.json`` answers when the local override is absent.
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

import run as launcher
from backend import config
from backend import harvester
from backend import orgunits
from backend import storage as storage_module
from backend.config import PLACEHOLDER_VALUE
from backend.models import HarvestRecord
from backend.scrapers import FetchResult
from backend.orgunits import (
    MATCH_EXACT,
    MATCH_HYPHEN,
    MATCH_LINKED,
    MATCH_SEGMENT,
    MATCH_UNMAPPED,
    SNAPSHOT_SCHEMA_VERSION,
    SNAPSHOT_UNIT_FIELDS,
    STATUS_EPFL_ONLY,
    STATUS_MAPPED,
    STATUS_UNRESOLVED,
    OrgUnitFetchError,
    OrgUnitRegistry,
    build_snapshot,
    diff_snapshots,
    extract_objects,
    fetch_orgunit_objects,
    get_registry,
    load_orgunit_objects,
    load_snapshot,
    normalize_key,
    parse_unit,
    resolve_hierarchy,
    summarize_units,
    write_snapshot,
)
from backend.server import create_server
from backend.storage import Storage

HARNESS = config.BASE_DIR / "tests" / "orgfilter_harness.js"

EPFL = "00000000-0000-0000-0000-000000000001"
ENAC = "00000000-0000-0000-0000-000000000002"
IIE = "00000000-0000-0000-0000-000000000003"
MACE = "00000000-0000-0000-0000-000000000004"
LEGACY = "00000000-0000-0000-0000-000000000005"
ORPHAN = "00000000-0000-0000-0000-000000000006"
IC = "00000000-0000-0000-0000-000000000007"
IINFCOM = "00000000-0000-0000-0000-000000000008"
DHLAB = "00000000-0000-0000-0000-000000000009"


def _raw(
    uuid,
    acronym,
    name_en,
    *,
    name_primary=None,
    unit_type=None,
    level=None,
    active=None,
    parent_uuid=None,
    parent_acronym=None,
    ancestors=(),
    infoscience_code=None,
    unit_code=None,
    legacy_id=None,
    url=None,
    director=(),
    closure=None,
    handle=None,
    titles=(),
    modified=None,
):
    """One OrgUnit search-result entry shaped like the CRIS answer.

    ``ancestors`` always gets the CRIS sentinel appended, as the real payload
    does for every unit.
    """
    metadata = {
        "dc.title": [{"value": name_en, "language": "en"}, *titles],
        "oairecerif.acronym": [{"value": acronym}],
    }
    if unit_type:
        metadata["dc.type"] = [{"value": unit_type}]
    if level is not None:
        metadata["epfl.orgUnit.level"] = [{"value": str(level)}]
    if active is not None:
        metadata["epfl.orgUnit.active"] = [{"value": "true" if active else "false"}]
    if parent_acronym or parent_uuid:
        metadata["organization.parentOrganization"] = [
            {"value": parent_acronym, "authority": parent_uuid}
        ]
    if ancestors:
        metadata["cris.virtual.parent-organization"] = [
            {"value": value, "authority": None}
            for value in (*ancestors, PLACEHOLDER_VALUE)
        ]
    for key, value in (
        ("epfl.unit.infoscienceCode", infoscience_code),
        ("epfl.unit.code", unit_code),
        ("cris.legacyId", legacy_id),
        ("oairecerif.identifier.url", url),
        ("epfl.orgUnit.closure", closure),
        ("dc.date.modified", modified),
    ):
        if value:
            metadata[key] = [{"value": value}]
    if director:
        metadata["crisou.director"] = [{"value": name} for name in director]
    return {
        "_embedded": {
            "indexableObject": {
                "uuid": uuid,
                "id": uuid,
                "name": name_primary or name_en,
                "handle": handle,
                "metadata": metadata,
                "inArchive": True,
                "discoverable": True,
                "withdrawn": False,
            }
        }
    }



def _indexable(entry):
    """The ``indexableObject`` of one search-result entry (what the parser takes)."""
    return entry["_embedded"]["indexableObject"]


def _raw_entries():
    """EPFL -> ENAC -> IIE -> MACE and EPFL -> IC -> IINFCOM -> DHLAB, plus edges."""
    return [
        _raw(EPFL, "EPFL", "Ecole polytechnique federale de Lausanne",
             unit_type="ECOLE", level=1, active=True),
        _raw(ENAC, "ENAC", "School of Architecture, Civil and Environmental Engineering",
             unit_type="FACULTE", level=2, active=True, parent_uuid=EPFL,
             parent_acronym="EPFL", url="https://enac.epfl.ch", unit_code="1000",
             infoscience_code="U1000", handle="20.500.14299/100"),
        _raw(IIE, "IIE", "Environmental Engineering Institute", unit_type="INSTITUT",
             level=3, active=True, parent_uuid=ENAC, parent_acronym="ENAC",
             ancestors=("EPFL",)),
        _raw(MACE, "MACE", "Microbiome Adaptation to the Changing Environment",
             name_primary="Adaptation du microbiome", unit_type="LABO", level=4,
             active=True, parent_uuid=IIE, parent_acronym="IIE",
             ancestors=("ENAC", "EPFL"), infoscience_code="U14257",
             url="https://mace.epfl.ch", director=("Altshuler, Ianina",),
             modified="2026-12-20T19:40:42Z"),
        _raw(LEGACY, "LEGACY", "Legacy Laboratory", active=False,
             closure="2024-08-23"),
        _raw(ORPHAN, "ORPHAN", "Orphan Group", unit_type="GROUPE", level=4,
             active=False, parent_acronym="UHD",
             parent_uuid="will be referenced::ACRONYM::UHD"),
        _raw(IC, "IC", "School of Computer and Communication Sciences",
             unit_type="FACULTE", level=2, active=True, parent_uuid=EPFL,
             parent_acronym="EPFL"),
        _raw(IINFCOM, "IINFCOM", "Institute of Computer and Communication Sciences",
             unit_type="INSTITUT", level=3, active=True, parent_uuid=IC,
             parent_acronym="IC", ancestors=("EPFL",)),
        _raw(DHLAB, "DHLAB", "Digital Humanities Laboratory", unit_type="LABO",
             level=4, active=True, parent_uuid=IINFCOM, parent_acronym="IINFCOM",
             ancestors=("IC", "EPFL")),
    ]


def _objects():
    """The same units as the registry receives them (parsed objects)."""
    return [_indexable(entry) for entry in _raw_entries()]


def _snapshot(objects=None, **kwargs):
    return build_snapshot(objects if objects is not None else _objects(), **kwargs)


def _unit(snapshot, uuid):
    for unit in snapshot["units"]:
        if unit["uuid"] == uuid:
            return unit
    raise AssertionError(f"unit {uuid} not in the snapshot")


def _record(source_keys, **fields):
    """A stored row as ``Storage.load_records()`` returns it."""
    record = {
        "canonical_id": "10.5281/zenodo.1",
        "source_keys": list(source_keys),
        "affiliations": [],
        "parent_orgs": [],
        "unit_managers": [],
        "url": "",
        "title": "Untitled record",
    }
    record.update(fields)
    return record


class ParsingTests(unittest.TestCase):
    """Metadata is transcribed, never invented: what the CRIS omits stays empty."""

    def test_sentinel_is_stripped_from_the_ancestor_chain(self) -> None:
        snapshot = _snapshot()
        mace = _unit(snapshot, MACE)
        # The published chain feeds resolve_hierarchy() only; the snapshot
        # serializes its effect (the resolved path), never the provenance.
        self.assertEqual(mace["path"], ["EPFL", "ENAC", "IIE", "MACE"])
        self.assertNotIn("ancestors", mace)
        self.assertNotIn(PLACEHOLDER_VALUE, json.dumps(snapshot))
        self.assertEqual(parse_unit(_objects()[3])["ancestors"], ["ENAC", "EPFL"])

    def test_absent_metadata_stays_empty(self) -> None:
        legacy = _unit(_snapshot(), LEGACY)
        for field in ("unit_type", "infoscience_code", "legacy_id", "url", "org_level",
                      "parent_uuid", "parent_acronym"):
            self.assertIsNone(legacy[field], field)
        self.assertEqual(legacy["director"], [])
        self.assertIsNone(parse_unit(_objects()[4])["parent_reported"])
        self.assertNotIn("parent_reported", legacy)

    def test_inactive_and_closed_units_are_kept(self) -> None:
        snapshot = _snapshot()
        legacy = _unit(snapshot, LEGACY)
        self.assertIs(legacy["active"], False)
        self.assertEqual(legacy["closure_date"], "2024-08-23")
        orphan = _unit(snapshot, ORPHAN)
        self.assertIs(orphan["active"], False)
        self.assertIsNone(orphan["closure_date"])

    def test_missing_active_flag_is_unknown_not_false(self) -> None:
        obj = _indexable(_raw(LEGACY, "X", "No flag"))
        self.assertIsNone(parse_unit(obj)["active"])

    def test_english_and_primary_names_are_separated(self) -> None:
        mace = _unit(_snapshot(), MACE)
        self.assertEqual(
            mace["name_en"], "Microbiome Adaptation to the Changing Environment"
        )
        self.assertEqual(mace["name_primary"], "Adaptation du microbiome")
        self.assertEqual(
            mace["titles"],
            [
                {
                    "value": "Microbiome Adaptation to the Changing Environment",
                    "language": "en",
                }
            ],
        )

    def test_code_handle_url_and_director_are_transcribed(self) -> None:
        snapshot = _snapshot()
        enac = _unit(snapshot, ENAC)
        self.assertEqual(enac["infoscience_code"], "U1000")
        self.assertEqual(enac["unit_code"], "1000")
        self.assertEqual(enac["handle"], "20.500.14299/100")
        self.assertEqual(enac["url"], "https://enac.epfl.ch")
        self.assertEqual(_unit(snapshot, MACE)["director"], ["Altshuler, Ianina"])

    def test_raw_metadata_is_opt_in(self) -> None:
        obj = _indexable(_raw(MACE, "MACE", "Microbiome"))
        self.assertNotIn("raw_metadata", parse_unit(obj))
        self.assertIn("raw_metadata", parse_unit(obj, include_raw=True))


class HierarchyTests(unittest.TestCase):
    """The tree follows the CRIS authorities; anything else is flagged."""

    def test_parent_faculty_institute_and_path(self) -> None:
        snapshot = _snapshot()
        mace = _unit(snapshot, MACE)
        self.assertEqual(mace["parent_uuid"], IIE)
        self.assertEqual(mace["parent_acronym"], "IIE")
        self.assertEqual(mace["faculty"], "ENAC")
        self.assertEqual(mace["institute"], "IIE")
        self.assertEqual(mace["path"], ["EPFL", "ENAC", "IIE", "MACE"])
        self.assertEqual(mace["depth"], 3)
        self.assertFalse(mace["parent_unresolved"])
        self.assertEqual(_unit(snapshot, EPFL)["path"], ["EPFL"])
        self.assertEqual(_unit(snapshot, EPFL)["faculty"], "EPFL")
        self.assertIsNone(_unit(snapshot, EPFL)["institute"])
        self.assertIsNone(_unit(snapshot, ENAC)["institute"])

    def test_parent_acronym_comes_from_the_resolved_unit(self) -> None:
        """A stale acronym in the payload never outranks the authority UUID."""
        objects = _objects()
        objects[3] = _indexable(
            _raw(
                MACE,
                "MACE",
                "Microbiome Adaptation to the Changing Environment",
                name_primary="Adaptation du microbiome",
                unit_type="LABO",
                level=4,
                active=True,
                parent_uuid=IIE,
                parent_acronym="WRONG",
            )
        )
        self.assertEqual(_unit(_snapshot(objects), MACE)["parent_acronym"], "IIE")

    def test_unresolved_parent_is_flagged_not_guessed(self) -> None:
        orphan = _unit(_snapshot(), ORPHAN)
        self.assertIsNone(orphan["parent_uuid"])
        self.assertTrue(orphan["parent_unresolved"])
        self.assertEqual(orphan["parent_acronym"], "UHD")
        # No level-2 ancestor is reachable: the root of its own path is used.
        self.assertEqual(orphan["faculty"], "ORPHAN")
        self.assertIsNone(orphan["institute"])
        self.assertEqual(orphan["path"], ["ORPHAN"])
        self.assertEqual(orphan["depth"], 0)

    def test_unknown_authority_uuid_is_flagged(self) -> None:
        objects = _objects()
        objects[5] = _indexable(
            _raw(
                ORPHAN,
                "ORPHAN",
                "Orphan Group",
                unit_type="GROUPE",
                level=4,
                active=False,
                parent_acronym="GONE",
                parent_uuid="11111111-2222-3333-4444-555555555555",
            )
        )
        orphan = _unit(_snapshot(objects), ORPHAN)
        self.assertIsNone(orphan["parent_uuid"])
        self.assertTrue(orphan["parent_unresolved"])

    def test_published_ancestor_chain_is_the_only_fallback(self) -> None:
        objects = _objects()
        objects[5] = _indexable(
            _raw(
                ORPHAN,
                "ORPHAN",
                "Orphan Group",
                unit_type="GROUPE",
                level=4,
                active=False,
                parent_acronym="UHD",
                parent_uuid="will be referenced::ACRONYM::UHD",
                ancestors=("ENAC", "EPFL"),
            )
        )
        orphan = _unit(_snapshot(objects), ORPHAN)
        self.assertTrue(orphan["parent_unresolved"])
        self.assertEqual(orphan["faculty"], "ENAC")
        self.assertEqual(orphan["path"], ["EPFL", "ENAC", "ORPHAN"])
        # The unresolvable parent itself is never inserted into the path.
        self.assertNotIn("UHD", orphan["path"])

    def test_parent_cycle_terminates(self) -> None:
        first = "00000000-0000-0000-0000-0000000000aa"
        second = "00000000-0000-0000-0000-0000000000bb"
        parsed = [
            parse_unit(_indexable(entry))
            for entry in (
                _raw(first, "AAA", "First", level=4, active=True, parent_uuid=second),
                _raw(second, "BBB", "Second", level=4, active=True, parent_uuid=first),
            )
        ]
        for unit in resolve_hierarchy(parsed):
            self.assertEqual(len(unit["path"]), 2)
            self.assertEqual(unit["depth"], 1)

    def test_snapshot_counts_describe_the_edge_cases(self) -> None:
        counts = summarize_units(_snapshot()["units"])
        self.assertEqual(counts["active"], {"true": 7, "false": 2, "unknown": 0})
        self.assertEqual(counts["unresolved_parents"], 1)
        self.assertEqual(counts["roots"], 3)  # EPFL, the closed legacy lab, the orphan
        self.assertEqual(counts["missing"]["unit_type"], 1)
        self.assertEqual(counts["missing"]["url"], 7)
        self.assertEqual(counts["by_type"]["LABO"], 2)


class SnapshotDiffTests(unittest.TestCase):
    """The update mode says exactly what moved between two snapshots."""

    @staticmethod
    def _changed_objects():
        objects = _objects()
        # renamed: MACE kept its tree, its English name changed.
        objects[3] = _indexable(_raw(MACE, "MACE", "Microbiome Adaptation Laboratory",
                                     name_primary="Adaptation du microbiome",
                                     unit_type="LABO", level=4, active=True,
                                     parent_uuid=IIE, parent_acronym="IIE",
                                     infoscience_code="U14257",
                                     url="https://mace.epfl.ch",
                                     director=("Altshuler, Ianina",)))
        # reparented: DHLAB moved from IINFCOM to IC.
        objects[8] = _indexable(_raw(DHLAB, "DHLAB", "Digital Humanities Laboratory",
                                     unit_type="LABO", level=4, active=True,
                                     parent_uuid=IC, parent_acronym="IC"))
        # status_changed: the closed legacy lab is active again.
        objects[4] = _indexable(_raw(LEGACY, "LEGACY", "Legacy Laboratory",
                                     active=True, closure="2024-08-23"))
        # metadata_modified: ENAC published another website.
        objects[1] = _indexable(
            _raw(ENAC, "ENAC", "School of Architecture, Civil and Environmental Engineering",
                 unit_type="FACULTE", level=2, active=True, parent_uuid=EPFL,
                 parent_acronym="EPFL", url="https://www.epfl.ch/schools/enac/",
                 unit_code="1000", infoscience_code="U1000",
                 handle="20.500.14299/100")
        )
        del objects[5]  # removed: the orphan vanished upstream
        objects.append(  # added: a new laboratory under IIE
            _indexable(_raw("00000000-0000-0000-0000-0000000000cc", "NEWLAB",
                            "New Laboratory", unit_type="LABO", level=4,
                            active=True, parent_uuid=IIE, parent_acronym="IIE"))
        )
        return objects

    def test_every_category_is_reported(self) -> None:
        report = diff_snapshots(_snapshot(), _snapshot(self._changed_objects()))
        self.assertEqual(
            report["counts"],
            {"added": 1, "removed": 1, "renamed": 1, "reparented": 1,
             "status_changed": 1, "metadata_modified": 2},
        )
        self.assertEqual(report["total_units"], {"before": 9, "after": 9})

        added = report["changes"]["added"][0]
        self.assertEqual((added["acronym"], added["parent_acronym"]), ("NEWLAB", "IIE"))
        self.assertEqual(report["changes"]["removed"][0]["acronym"], "ORPHAN")

        renamed = report["changes"]["renamed"][0]
        self.assertEqual(renamed["unit"]["acronym"], "MACE")
        self.assertEqual(
            renamed["before"],
            {"name_en": "Microbiome Adaptation to the Changing Environment"},
        )
        self.assertEqual(
            renamed["after"], {"name_en": "Microbiome Adaptation Laboratory"}
        )

        reparented = report["changes"]["reparented"][0]
        self.assertEqual(reparented["unit"]["acronym"], "DHLAB")
        self.assertEqual(
            reparented["before"], {"parent_uuid": IINFCOM, "parent_acronym": "IINFCOM"}
        )
        self.assertEqual(
            reparented["after"], {"parent_uuid": IC, "parent_acronym": "IC"}
        )

        status = report["changes"]["status_changed"][0]
        self.assertEqual(status["unit"]["acronym"], "LEGACY")
        self.assertEqual(status["before"], {"active": False})
        self.assertEqual(status["after"], {"active": True})

    def test_metadata_modified_lists_the_columns_that_changed(self) -> None:
        report = diff_snapshots(_snapshot(), _snapshot(self._changed_objects()))
        modified = {
            item["unit"]["acronym"]: item
            for item in report["changes"]["metadata_modified"]
        }
        self.assertEqual(
            modified["ENAC"]["after"], {"url": "https://www.epfl.ch/schools/enac/"}
        )
        # A reparent also moves the resolved path/institute of the moved unit.
        self.assertEqual(modified["DHLAB"]["after"]["path"], ["EPFL", "IC", "DHLAB"])
        self.assertIn("institute", modified["DHLAB"]["after"])
        self.assertNotIn("MACE", modified)
        self.assertNotIn("LEGACY", modified)


    def test_an_unchanged_registry_diffs_to_nothing(self) -> None:
        """An upstream timestamp alone is not an edit: it is not even read."""
        objects = _objects()
        objects[3] = _indexable(
            _raw(MACE, "MACE", "Microbiome Adaptation to the Changing Environment",
                 name_primary="Adaptation du microbiome", unit_type="LABO", level=4,
                 active=True, parent_uuid=IIE, parent_acronym="IIE",
                 infoscience_code="U14257", url="https://mace.epfl.ch",
                 director=("Altshuler, Ianina",), modified="2026-12-22T08:00:00Z")
        )
        report = diff_snapshots(_snapshot(), _snapshot(objects))
        self.assertEqual(
            report["counts"],
            {"added": 0, "removed": 0, "renamed": 0, "reparented": 0,
             "status_changed": 0, "metadata_modified": 0},
        )

    def test_samples_are_capped(self) -> None:
        objects = _objects()
        for index in range(4):
            objects.append(
                _indexable(
                    _raw(f"00000000-0000-0000-0000-0000000001{index:02d}",
                         f"NEW{index}", f"New unit {index}", unit_type="LABO",
                         level=4, active=True, parent_uuid=IIE, parent_acronym="IIE")
                )
            )
        report = diff_snapshots(_snapshot(), _snapshot(objects), samples=2)
        self.assertEqual(report["counts"]["added"], 4)
        self.assertEqual(len(report["changes"]["added"]), 2)


EESD_AFFILIATION = (
    "Earthquake Engineering and Structural Dynamics Laboratory (EESD), "
    "School of Architecture, Civil and Environmental Engineering (ENAC), "
    "École Polytechnique Fédérale de Lausanne (EPFL), 1015 Lausanne, Switzerland."
)


class MatchingTests(unittest.TestCase):
    """The pipeline: CRIS link, exact, hyphen, segment - or nothing at all."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = OrgUnitRegistry.from_snapshot(_snapshot())

    def _match(self, source_keys, **fields):
        return self.registry.match_record(_record(source_keys, **fields))

    def test_an_infoscience_row_keeps_its_cris_units(self) -> None:
        """Infoscience-only and merged rows are labelled with the structural link."""
        for keys in (["infoscience"], ["infoscience", "zenodo"]):
            with self.subTest(keys=keys):
                match = self._match(keys, affiliations=["DHLAB"])
                self.assertEqual(match["match_method"], MATCH_LINKED)
                self.assertEqual(match["match_status"], STATUS_MAPPED)
                self.assertEqual(match["orgunit_uuid"], DHLAB)
        # Its parent_orgs are read exactly like its affiliations.
        parent_org = self._match(["infoscience"], parent_orgs=["EPFL-ENAC-IIE-MACE"])
        self.assertEqual(
            (parent_org["match_method"], parent_org["orgunit_uuid"]),
            (MATCH_LINKED, MACE),
        )

    def test_a_canonical_name_matches_exactly(self) -> None:
        for name in (
            "Microbiome Adaptation to the Changing Environment",
            "adaptation du microbiome",
        ):
            with self.subTest(name=name):
                match = self._match(["zenodo"], affiliations=[name])
                self.assertEqual(
                    (match["match_method"], match["orgunit_uuid"]), (MATCH_EXACT, MACE)
                )

    def test_an_acronym_or_a_uuid_matches_exactly(self) -> None:
        match = self._match(["zenodo"], affiliations=["  mace.  "])
        self.assertEqual(
            (match["match_method"], match["orgunit_uuid"]), (MATCH_EXACT, MACE)
        )
        entry = match["orgunit_matches"][0]
        self.assertEqual(entry["faculty"], "ENAC")
        self.assertEqual(entry["institute"], "IIE")
        self.assertEqual(entry["path"], ["EPFL", "ENAC", "IIE", "MACE"])
        self.assertEqual(entry["unit_type"], "LABO")
        self.assertIs(entry["active"], True)
        by_uuid = self._match(["zenodo"], affiliations=[MACE])
        self.assertEqual(
            (by_uuid["match_method"], by_uuid["orgunit_uuid"]), (MATCH_EXACT, MACE)
        )

    def test_a_hyphenated_code_matches_its_deepest_registered_part(self) -> None:
        deep = self._match(["zenodo"], affiliations=["EPFL-ENAC-IIE-MACE"])
        self.assertEqual(deep["match_method"], MATCH_HYPHEN)
        self.assertEqual([e["acronym"] for e in deep["orgunit_matches"]], ["MACE"])
        # Only the right-hand part of the code is read: a code naming a unit the
        # registry does not know never falls back to its school.
        unknown = self._match(["zenodo"], affiliations=["EPFL-ENAC-IIC-LSMS"])
        self.assertEqual(unknown["match_status"], STATUS_EPFL_ONLY)
        self.assertEqual([e["acronym"] for e in unknown["orgunit_matches"]], ["EPFL"])

    def test_a_short_acronym_matches_only_as_written(self) -> None:
        """``IC`` is also an ordinary word: it counts only in its own upper case."""
        self.assertEqual(
            self._match(["zenodo"], affiliations=["ic"])["match_method"], MATCH_UNMAPPED
        )
        exact = self._match(["zenodo"], affiliations=["IC"])
        self.assertEqual(
            (exact["match_method"], exact["orgunit_uuid"]), (MATCH_EXACT, IC)
        )
        # The same guard holds inside a hyphenated code.
        self.assertEqual(
            self._match(["zenodo"], affiliations=["EPFL-ENAC-ic"])["match_status"],
            STATUS_EPFL_ONLY,
        )
        hyphen = self._match(["zenodo"], affiliations=["EPFL-ENAC-IC"])
        self.assertEqual(
            (hyphen["match_method"], hyphen["orgunit_uuid"]), (MATCH_HYPHEN, IC)
        )

    def test_the_segments_of_an_affiliation_name_the_deepest_unit(self) -> None:
        match = self._match(["zenodo"], affiliations=[EESD_AFFILIATION])
        self.assertEqual(match["match_method"], MATCH_SEGMENT)
        self.assertEqual(match["match_status"], STATUS_MAPPED)
        # EESD is not in the fixture registry: the school it names answers, and
        # the root EPFL entry never rides along.
        self.assertEqual([e["acronym"] for e in match["orgunit_matches"]], ["ENAC"])

    def test_every_delimiter_separates_the_segments(self) -> None:
        for affiliation in (
            "Environmental Engineering (IIE); EPFL",
            "Environmental Engineering (IIE) / EPFL",
            "Environmental Engineering (IIE) · EPFL",
            "Environmental Engineering, IIE, EPFL",
        ):
            with self.subTest(affiliation=affiliation):
                match = self._match(["zenodo"], affiliations=[affiliation])
                self.assertEqual(match["match_method"], MATCH_SEGMENT)
                self.assertEqual(
                    [e["acronym"] for e in match["orgunit_matches"]], ["IIE"]
                )
        # A hyphenated code inside a segment is read by the hyphen step.
        nested = self._match(
            ["zenodo"], affiliations=["EPFL-ENAC-IIE-MACE, Switzerland"]
        )
        self.assertEqual(nested["match_method"], MATCH_SEGMENT)
        self.assertEqual(nested["orgunit_uuid"], MACE)

    def test_a_bare_epfl_mention_is_epfl_only(self) -> None:
        for affiliation in (
            "EPFL",
            "EPFL, Switzerland",
            "Associate Professor at EPFL",
            "Ecole Polytechnique Federale de Lausanne (EPFL)",
        ):
            with self.subTest(affiliation=affiliation):
                match = self._match(["zenodo"], affiliations=[affiliation])
                self.assertEqual(match["match_status"], STATUS_EPFL_ONLY)
                self.assertEqual(
                    [e["acronym"] for e in match["orgunit_matches"]], ["EPFL"]
                )
        # One real unit next to the root is a mapped record, not epfl_only.
        mapped = self._match(["zenodo"], affiliations=["EPFL", "MACE"])
        self.assertEqual(mapped["match_status"], STATUS_MAPPED)
        self.assertEqual(mapped["orgunit_uuid"], MACE)
        self.assertEqual(
            [e["acronym"] for e in mapped["orgunit_matches"]], ["MACE", "EPFL"]
        )

    def test_the_root_never_outranks_a_unit_without_a_level(self) -> None:
        """``org_level`` is optional in the CRIS: the root must not win."""
        self.assertIsNone(_unit(_snapshot(), LEGACY)["org_level"])
        match = self._match(["zenodo"], affiliations=["EPFL · Legacy Laboratory"])
        self.assertEqual(match["match_status"], STATUS_MAPPED)
        self.assertEqual(match["match_method"], MATCH_SEGMENT)
        self.assertEqual(match["orgunit_uuid"], LEGACY)
        self.assertEqual([e["acronym"] for e in match["orgunit_matches"]], ["LEGACY"])

    def test_nothing_else_maps_the_record(self) -> None:
        """External, empty, misspelled or swapped data stays unresolved."""
        cases = [
            {"affiliations": ["ETH Zurich, Department of Environmental Systems"]},
            {"affiliations": ["RISE Research Institutes of Sweden, Borås"]},
            {"affiliations": ["École Polytechnique Fédérale de Lausann"]},  # typo
            {"affiliations": ["Ianina Altshuler"]},  # a first name, not a unit
            {"affiliations": ["U14257"]},  # a CRIS code is not a name
            {"url": "https://doi.org/10.5075/epfl-pvlab-100"},  # a DOI is not a unit
            {},  # no metadata at all
        ]
        for fields in cases:
            with self.subTest(fields=fields):
                match = self._match(["zenodo"], **fields)
                self.assertEqual(match["match_status"], STATUS_UNRESOLVED)
                self.assertEqual(match["match_method"], MATCH_UNMAPPED)
                self.assertIsNone(match["orgunit_uuid"])
                self.assertEqual(match["orgunit_matches"], [])
        # A metadata-only Infoscience row proves nothing either.
        self.assertEqual(
            self._match(["infoscience"])["match_status"], STATUS_UNRESOLVED
        )

    def test_an_ambiguous_name_is_not_guessed(self) -> None:
        objects = _objects()
        objects.append(
            _indexable(
                _raw("00000000-0000-0000-0000-0000000000dd", "TWIN",
                     "Microbiome Adaptation to the Changing Environment",
                     unit_type="LABO", level=4, active=True, parent_uuid=IIE,
                     parent_acronym="IIE")
            )
        )
        registry = OrgUnitRegistry.from_snapshot(_snapshot(objects))
        match = registry.match_record(
            _record(["zenodo"],
                    affiliations=["Microbiome Adaptation to the Changing Environment"])
        )
        self.assertEqual(match["match_method"], MATCH_UNMAPPED)

    def test_every_matched_unit_is_listed_most_specific_first(self) -> None:
        match = self._match(["zenodo"], affiliations=["ENAC", "MACE", "IIE"])
        self.assertEqual(
            [entry["acronym"] for entry in match["orgunit_matches"]],
            ["MACE", "IIE", "ENAC"],
        )
        self.assertEqual(match["orgunit_uuid"], MACE)

    def test_the_link_outranks_the_string_it_reads(self) -> None:
        match = self._match(
            ["infoscience", "zenodo"], affiliations=["MACE"], parent_orgs=["IIE"]
        )
        self.assertEqual(match["match_method"], MATCH_LINKED)
        self.assertEqual(
            [entry["match_method"] for entry in match["orgunit_matches"]],
            [MATCH_LINKED, MATCH_LINKED],
        )

    def test_normalized_key_folds_case_spacing_and_a_trailing_period(self) -> None:
        """The key the dashboard deduplicates published affiliations on."""
        tail = "École Polytechnique Fédérale de Lausanne (EPFL), 1015 Lausanne, Switzerland"
        self.assertEqual(normalize_key(tail + "."), normalize_key(tail))
        self.assertEqual(normalize_key("  " + tail.upper() + "  "), normalize_key(tail))
        self.assertNotEqual(normalize_key(tail + " (EPFL)"), normalize_key(tail))

    def test_annotation_never_touches_the_stored_fields(self) -> None:
        record = _record(["zenodo"], affiliations=["MACE"])
        annotated = self.registry.annotate([record])[0]
        self.assertNotIn("match_method", record)
        self.assertEqual(record["affiliations"], ["MACE"])
        self.assertEqual(annotated["affiliations"], ["MACE"])
        self.assertEqual(annotated["match_method"], MATCH_EXACT)
        self.assertEqual(annotated["orgunit_uuid"], MACE)

    def test_without_a_snapshot_nothing_is_annotated(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            missing = Path(folder) / "orgunits.json"
            self.assertIsNone(get_registry(missing))
            self.assertIsNone(load_snapshot(missing))


class SeedMatchingTests(unittest.TestCase):
    """The committed 1319-unit seed maps the affiliations the store publishes."""

    @classmethod
    def setUpClass(cls) -> None:
        seed = config.BASE_DIR / "assets" / "seed" / "orgunits.json"
        cls.registry = OrgUnitRegistry.from_snapshot(load_snapshot(seed))

    def _match(self, *affiliations, keys=("zenodo",)):
        return self.registry.match_record(
            _record(list(keys), affiliations=list(affiliations))
        )

    def test_the_declared_lab_path_lands_on_the_lab(self) -> None:
        match = self._match("EPFL-ENAC-IIC-LSMS")
        self.assertEqual(match["match_method"], MATCH_HYPHEN)
        self.assertEqual(match["match_status"], STATUS_MAPPED)
        entry = match["orgunit_matches"][0]
        self.assertEqual(entry["acronym"], "LSMS")
        self.assertEqual(entry["institute"], "IIC")
        self.assertEqual(entry["path"], ["EPFL", "ENAC", "IIC", "LSMS"])

    def test_the_parenthesized_eesd_affiliation_lands_on_eesd(self) -> None:
        match = self._match(EESD_AFFILIATION)
        self.assertEqual(match["match_method"], MATCH_SEGMENT)
        self.assertEqual([e["acronym"] for e in match["orgunit_matches"]], ["EESD"])

    def test_an_infoscience_parent_org_is_a_structural_link(self) -> None:
        match = self._match("EPFL-ENAC-IIE-ECOL", keys=("infoscience",))
        self.assertEqual(match["match_method"], MATCH_LINKED)
        self.assertEqual(match["orgunit_matches"][0]["acronym"], "ECOL")

    def test_external_typo_and_bare_epfl_affiliations(self) -> None:
        for affiliation in (
            "ETH Zurich, Department of Environmental Systems Sciences",
            "RISE Research Institutes of Sweden, Brinellgatan 4, 504 62 Borås",
            "École Polytechnique Fédérale de Lausann",
            "Spotify, Stockholm",
        ):
            with self.subTest(affiliation=affiliation):
                match = self._match(affiliation)
                self.assertEqual(match["match_status"], STATUS_UNRESOLVED)
                self.assertEqual(match["orgunit_matches"], [])
        epfl = self._match("EPFL, Switzerland")
        self.assertEqual(epfl["match_status"], STATUS_EPFL_ONLY)
        self.assertEqual(
            [entry["acronym"] for entry in epfl["orgunit_matches"]], ["EPFL"]
        )


class SnapshotStorageTests(unittest.TestCase):
    """The snapshot is a versioned file that round-trips, and every dump loads."""

    def test_round_trip_and_uuid_ordering(self) -> None:
        snapshot = _snapshot()
        self.assertEqual(
            [unit["uuid"] for unit in snapshot["units"]],
            sorted(unit["uuid"] for unit in snapshot["units"]),
        )
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "orgunits.json"
            self.assertEqual(write_snapshot(snapshot, target), target)
            loaded = load_snapshot(target)
        self.assertEqual(loaded["total_units"], 9)
        self.assertEqual(loaded["schema_version"], "1.0")
        self.assertEqual(loaded["source"]["page_size"], config.ORGUNIT_PAGE_SIZE)
        self.assertEqual(loaded["units"], snapshot["units"])
        # The file carries the query columns only, never the build-time provenance.
        for unit in loaded["units"]:
            self.assertEqual(sorted(unit), sorted(SNAPSHOT_UNIT_FIELDS))

    def test_load_reports_nothing_for_a_missing_or_foreign_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            missing = Path(folder) / "orgunits.json"
            self.assertIsNone(load_snapshot(missing))
            broken = Path(folder) / "broken.json"
            broken.write_text("{not json", encoding="utf-8")
            self.assertIsNone(load_snapshot(broken))
            payload = Path(folder) / "payload.json"
            payload.write_text('{"items": []}', encoding="utf-8")
            self.assertIsNone(load_snapshot(payload))

    def test_every_known_dump_shape_is_accepted(self) -> None:
        entries = _raw_entries()
        self.assertEqual(len(extract_objects(entries)), 9)
        page = {
            "_embedded": {
                "searchResult": {
                    "page": {"totalElements": 9},
                    "_embedded": {"objects": entries},
                }
            }
        }
        self.assertEqual(len(extract_objects(page)), 9)
        self.assertEqual(len(extract_objects({"objects": entries})), 9)
        self.assertEqual(len(extract_objects(_objects())), 9)
        self.assertEqual(len(extract_objects(_snapshot(include_raw=True))), 9)

    def test_unsupported_dumps_raise(self) -> None:
        with self.assertRaises(ValueError):
            extract_objects({"nothing": "here"})
        with self.assertRaises(ValueError):
            extract_objects(_snapshot())  # no raw_metadata embedded

    def test_dump_file_is_read_offline(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            dump = Path(folder) / "dump.json"
            dump.write_text(json.dumps(_raw_entries()), encoding="utf-8")
            self.assertEqual(len(load_orgunit_objects(dump)), 9)

    def test_fetch_walks_pages_until_total_pages(self) -> None:
        entries = _raw_entries()
        pages = {
            0: ({"totalElements": 12, "totalPages": 2}, entries[:6]),
            1: ({"totalElements": 12, "totalPages": 2}, entries[6:]),
        }

        def fake_page(session, params, page):
            page_info, objects = pages[page]
            payload = {
                "_embedded": {
                    "searchResult": {
                        "page": page_info,
                        "_embedded": {"objects": objects},
                    }
                }
            }
            return payload, {"status": 200}

        with mock.patch(
            "backend.scrapers.infoscience.request_search_page", side_effect=fake_page
        ) as request_page, mock.patch.object(orgunits.time, "sleep"):
            result = fetch_orgunit_objects()
        self.assertEqual(result["pages"], 2)
        self.assertEqual(result["total"], 12)
        self.assertEqual(len(result["objects"]), 9)
        self.assertEqual(request_page.call_count, 2)
        first_params = request_page.call_args_list[0][0][1]
        self.assertEqual(first_params["f.entityType"], "orgunit,equals")
        self.assertEqual(first_params["size"], config.ORGUNIT_PAGE_SIZE)
        self.assertEqual(first_params["page"], 0)

    def test_fetch_retries_then_gives_up(self) -> None:
        failure = (None, {"status": 429, "error": "HTTP 429", "retry_after": 1})
        with mock.patch(
            "backend.scrapers.infoscience.request_search_page", return_value=failure
        ) as request_page, mock.patch.object(orgunits.time, "sleep"), self.assertLogs(
            orgunits.logger, "WARNING"
        ):
            with self.assertRaises(OrgUnitFetchError):
                fetch_orgunit_objects()
        self.assertEqual(request_page.call_count, config.ORGUNIT_FETCH_RETRIES)


class OrgUnitCliTests(unittest.TestCase):
    """``python run.py --orgunits`` writes the snapshot and prints the diff."""

    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.snapshot_path = root / "orgunits.json"
        self.dump_path = root / "dump.json"
        self.path_patch = mock.patch.object(
            config, "ORGUNIT_SNAPSHOT_PATH", self.snapshot_path
        )
        self.path_patch.start()
        # No seed either: the diff starts from "nothing on disk".
        self.seed_patch = mock.patch.object(
            config, "ORGUNIT_SEED_PATH", root / "seed" / "orgunits.json"
        )
        self.seed_patch.start()

    def tearDown(self) -> None:
        self.seed_patch.stop()
        self.path_patch.stop()
        self.tempdir.cleanup()

    def _run(self, argv):
        args = launcher.build_parser().parse_args(argv)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = launcher.run_orgunits(args)
        return code, buffer.getvalue()

    def _write_dump(self, entries) -> None:
        self.dump_path.write_text(json.dumps(entries), encoding="utf-8")

    def test_parser_accepts_the_registry_flags(self) -> None:
        parsed = launcher.build_parser().parse_args(
            ["--orgunits", "--orgunits-from", "dump.json", "--orgunits-raw"]
        )
        self.assertTrue(parsed.orgunits)
        self.assertEqual(parsed.orgunits_from, "dump.json")
        self.assertTrue(parsed.orgunits_raw)
        self.assertTrue(
            launcher.build_parser().parse_args(["--orgunits-diff"]).orgunits_diff
        )
        self.assertFalse(launcher.build_parser().parse_args([]).orgunits)

    def test_the_orgunit_flags_need_a_registry_action(self) -> None:
        """``--orgunits-from`` alone must not silently start the dashboard."""
        for argv in (["--orgunits-from", "dump.json"], ["--orgunits-raw"]):
            with self.subTest(argv=argv):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = launcher.main(argv)
                self.assertEqual(code, 2)
                self.assertIn(
                    "only makes sense with --orgunits or --orgunits-diff",
                    err.getvalue(),
                )

    def test_update_then_diff_reports_no_change(self) -> None:
        self._write_dump(_raw_entries())
        code, output = self._run(
            ["--orgunits", "--orgunits-from", str(self.dump_path)]
        )
        self.assertEqual(code, 0)
        self.assertIn("OrgUnits           : 9", output)
        self.assertIn("unresolved parent: 1", output)
        self.assertIn("No previous snapshot on disk: nothing to diff.", output)
        self.assertTrue(self.snapshot_path.is_file())

        code, output = self._run(
            ["--orgunits", "--orgunits-from", str(self.dump_path), "--orgunits-diff"]
        )
        self.assertEqual(code, 0)
        self.assertIn("added             : 0", output)
        self.assertIn("metadata_modified : 0", output)
        self.assertIn("--orgunits-diff: snapshot not written.", output)

    def test_diff_prints_the_changed_units(self) -> None:
        self._write_dump(_raw_entries())
        self._run(["--orgunits", "--orgunits-from", str(self.dump_path)])
        entries = _raw_entries()
        del entries[5]  # the orphan is gone
        self._write_dump(entries)
        code, output = self._run(
            ["--orgunits", "--orgunits-from", str(self.dump_path), "--orgunits-diff"]
        )
        self.assertEqual(code, 0)
        self.assertIn("removed           : 1", output)
        self.assertIn("ORPHAN", output)


class ApiAndMirrorTests(unittest.TestCase):
    """The dashboard and the JSON mirror carry the match, SQLite stays raw."""

    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.snapshot_path = root / "orgunits.json"
        write_snapshot(_snapshot(), self.snapshot_path)
        self.storage = Storage(
            db_path=root / "harvester.db", mirror_path=root / "dataset_cache.json"
        )
        self.storage.upsert_records(
            [
                HarvestRecord(
                    canonical_id="10.5281/zenodo.1",
                    source="zenodo",
                    source_keys=["zenodo"],
                    title="Zenodo row",
                    affiliations=["MACE"],
                ),
                HarvestRecord(
                    canonical_id="infoscience-20.500.14299/9",
                    source="infoscience",
                    source_keys=["infoscience"],
                    title="Infoscience row",
                    affiliations=["ETH Zurich"],
                ),
            ]
        )
        self.path_patch = mock.patch.object(
            config, "ORGUNIT_SNAPSHOT_PATH", self.snapshot_path
        )
        self.path_patch.start()
        self.storage_patch = mock.patch.object(
            storage_module, "_default_storage", self.storage
        )
        self.storage_patch.start()
        self.server = create_server("127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.storage_patch.stop()
        self.path_patch.stop()
        self.storage.close()
        self.tempdir.cleanup()

    def _get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def test_api_data_carries_the_unit_match_and_the_registry_summary(self) -> None:
        data = self._get("/api/data")
        self.assertEqual(data["orgunits"]["units"], 9)
        self.assertTrue(data["orgunits"]["generated_at"])
        items = {item["canonical_id"]: item for item in data["items"]}
        matched = items["10.5281/zenodo.1"]
        self.assertEqual(matched["match_method"], MATCH_EXACT)
        self.assertEqual(matched["orgunit_uuid"], MACE)
        self.assertEqual(matched["affiliations"], ["MACE"])
        unmatched = items["infoscience-20.500.14299/9"]
        self.assertEqual(unmatched["match_method"], MATCH_UNMAPPED)
        self.assertEqual(unmatched["match_status"], STATUS_UNRESOLVED)
        self.assertIsNone(unmatched["orgunit_uuid"])
        self.assertEqual(unmatched["orgunit_matches"], [])

    def test_stored_rows_keep_their_raw_metadata(self) -> None:
        self._get("/api/data")
        stored = self.storage.get_record("10.5281/zenodo.1")
        self.assertEqual(stored["affiliations"], ["MACE"])
        self.assertNotIn("match_method", stored)
        self.assertNotIn("orgunit_matches", stored)

    def test_mirror_publishes_the_annotation(self) -> None:
        self.storage.export_json_mirror()
        payload = json.loads(self.storage.mirror_path.read_text(encoding="utf-8"))
        items = {item["canonical_id"]: item for item in payload["items"]}
        self.assertEqual(items["10.5281/zenodo.1"]["orgunit_uuid"], MACE)
        self.assertEqual(payload["record_count"], 2)

    def test_without_a_registry_nothing_is_annotated(self) -> None:
        """Neither the override nor the bundled seed: everything stays unmapped."""
        root = Path(self.tempdir.name)
        with mock.patch.object(config, "ORGUNIT_SNAPSHOT_PATH", root / "absent.json"):
            with mock.patch.object(
                config, "ORGUNIT_SEED_PATH", root / "seed" / "absent.json"
            ):
                data = self._get("/api/data")
        self.assertIsNone(data["orgunits"])
        self.assertNotIn("match_method", data["items"][0])

    def test_api_harvest_returns_annotated_items_and_the_registry_summary(self) -> None:
        """A live harvest keeps the dashboard's OrgUnit state, and writes nothing."""
        before = self.snapshot_path.read_bytes()
        zenodo = FetchResult(
            source="zenodo",
            records=[
                HarvestRecord(
                    canonical_id="10.5281/zenodo.77",
                    source="zenodo",
                    source_keys=["zenodo"],
                    title="Freshly harvested row",
                    affiliations=["MACE"],
                    publication_date="2026-12-21",
                    created_date="2026-12-21",
                )
            ],
        )
        infoscience = FetchResult(source="infoscience")
        with mock.patch.object(
            harvester, "fetch_zenodo_records", return_value=zenodo
        ), mock.patch.object(
            harvester, "fetch_infoscience_records", return_value=infoscience
        ):
            payload = self._get("/api/harvest?from=2026-12-15&to=2026-12-21&type=dataset")

        self.assertEqual(payload["orgunits"]["units"], 9)
        self.assertEqual(payload["orgunits"], self._get("/api/data")["orgunits"])
        items = {item["canonical_id"]: item for item in payload["items"]}
        fresh = items["10.5281/zenodo.77"]
        self.assertEqual(fresh["match_method"], MATCH_EXACT)
        self.assertEqual(fresh["orgunit_uuid"], MACE)
        self.assertEqual(fresh["affiliations"], ["MACE"])
        self.assertEqual([match["acronym"] for match in fresh["orgunit_matches"]], ["MACE"])
        # The pre-existing stored rows come back annotated as well.
        self.assertEqual(items["10.5281/zenodo.1"]["match_method"], MATCH_EXACT)
        self.assertEqual(
            items["infoscience-20.500.14299/9"]["match_method"], MATCH_UNMAPPED
        )
        self.assertEqual(payload["partition"]["stored_total"], 3)

        self.assertEqual(self.snapshot_path.read_bytes(), before, "the snapshot is read only")
        stored = self.storage.get_record("10.5281/zenodo.77")
        self.assertEqual(stored["affiliations"], ["MACE"])
        self.assertNotIn("match_method", stored)


class SnapshotPrecedenceTests(unittest.TestCase):
    """``data/orgunits.json`` overrides the committed seed; neither means ``None``."""

    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.override = root / "orgunits.json"
        self.seed = root / "seed" / "orgunits.json"
        self.seed.parent.mkdir(parents=True)
        self.patches = [
            mock.patch.object(config, "ORGUNIT_SNAPSHOT_PATH", self.override),
            mock.patch.object(config, "ORGUNIT_SEED_PATH", self.seed),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        self.tempdir.cleanup()

    def test_the_seed_answers_when_the_local_override_is_absent(self) -> None:
        write_snapshot(_snapshot(), self.seed)
        registry = get_registry()
        self.assertIsNotNone(registry)
        self.assertEqual(registry.summary()["units"], 9)
        self.assertEqual(load_snapshot()["total_units"], 9)

    def test_the_local_override_wins_over_the_seed(self) -> None:
        write_snapshot(_snapshot(), self.seed)
        # A refresh wrote fewer units: the override is what the app must read.
        write_snapshot(_snapshot(objects=_objects()[:4]), self.override)
        self.assertEqual(get_registry().summary()["units"], 4)
        self.assertEqual(load_snapshot()["total_units"], 4)
        # An explicit path still pins exactly one file.
        self.assertEqual(get_registry(self.seed).summary()["units"], 9)

    def test_an_unusable_override_falls_back_to_the_seed(self) -> None:
        write_snapshot(_snapshot(), self.seed)
        self.override.write_text("{ not json", encoding="utf-8")
        self.assertEqual(get_registry().summary()["units"], 9)

    def test_without_either_file_nothing_is_annotated(self) -> None:
        self.assertIsNone(load_snapshot())
        self.assertIsNone(get_registry())

    def test_concurrent_readers_share_one_registry(self) -> None:
        """The cache is rebound under a lock: one build, one object for everyone."""
        write_snapshot(_snapshot(), self.override)
        original = OrgUnitRegistry.from_snapshot
        builds = []

        def counting(payload):
            builds.append(1)
            return original(payload)

        start = threading.Barrier(6)
        results = []

        def worker() -> None:
            start.wait(10)
            for _ in range(20):
                results.append(get_registry())

        with mock.patch.object(
            OrgUnitRegistry, "from_snapshot", side_effect=counting
        ):
            threads = [threading.Thread(target=worker) for _ in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        self.assertEqual(len(results), 120)
        self.assertEqual(results[0].summary()["units"], 9)
        self.assertTrue(all(registry is results[0] for registry in results))
        self.assertEqual(len(builds), 1, "the snapshot is parsed once")
        self.assertIsInstance(orgunits._REGISTRY_CACHE, tuple)


class CommittedSeedTests(unittest.TestCase):
    """The committed seed: valid, slim, complete, and unchanged by a rewrite."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.seed = Path(config.ORGUNIT_SEED_PATH)

    def test_the_committed_seed_is_valid_and_ships_inside_assets(self) -> None:
        """The copy the build bundles parses on its own, with no local override."""
        assets = (config.BASE_DIR / "assets").resolve()
        self.assertIn(assets, self.seed.resolve().parents, "the seed ships in assets/")
        spec = (config.BASE_DIR / "ENAC-IT4R-Harvester.spec").read_text(
            encoding="utf-8"
        )
        # The spec bundles the whole directory that carries the seed.
        self.assertIn('(str(ROOT / "assets"), "assets")', spec)
        payload = load_snapshot(self.seed)
        self.assertIsNotNone(payload, "the committed seed must parse as a snapshot")
        self.assertEqual(payload["schema_version"], SNAPSHOT_SCHEMA_VERSION)
        self.assertEqual(payload["total_units"], len(payload["units"]))
        self.assertGreater(payload["total_units"], 0)
        self.assertRegex(payload["generated_at"], r"^\d{4}-\d{2}-\d{2}T")
        # A fresh clone reads exactly this file while no local override exists.
        with mock.patch.object(
            config, "ORGUNIT_SNAPSHOT_PATH", self.seed.parent / "absent.json"
        ):
            self.assertEqual(load_snapshot(), payload)

    def test_the_committed_seed_is_slim_complete_and_diff_clean(self) -> None:
        """Query columns only, a closed hierarchy, and no diff when rewritten."""
        payload = load_snapshot(self.seed)
        self.assertIsNotNone(payload, "the committed seed must parse as a snapshot")
        units = payload["units"]
        fields = set(SNAPSHOT_UNIT_FIELDS)
        for unit in units:
            self.assertEqual(set(unit), fields, unit.get("acronym") or unit["uuid"])
        uuids = {unit["uuid"] for unit in units}
        self.assertEqual(len(uuids), len(units), "one row per unit")
        self.assertEqual(payload["counts"], summarize_units(units))
        for unit in units:
            if unit["parent_uuid"] is not None:
                self.assertIn(unit["parent_uuid"], uuids, unit["acronym"])
            self.assertEqual(unit["depth"], len(unit["path"]) - 1)
        report = diff_snapshots(payload, payload)
        self.assertEqual(sum(report["counts"].values()), 0)
        # Writing the payload back reproduces the committed bytes: the file is
        # exactly the minified document ``write_snapshot()`` emits.
        self.assertNotIn(b"\n", self.seed.read_bytes())
        with tempfile.TemporaryDirectory() as folder:
            rebuilt = write_snapshot(payload, Path(folder) / "orgunits.json")
            self.assertEqual(rebuilt.read_bytes(), self.seed.read_bytes())


class OrgFilterMarkupTests(unittest.TestCase):
    """The Organisation block is a native, collapsed ``<details>``."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.page = (config.BASE_DIR / "frontend" / "index.html").read_text(
            encoding="utf-8"
        )

    def test_the_organisation_block_is_collapsed_by_default(self) -> None:
        self.assertIn('<details class="org-filters" id="org-filters">', self.page)
        self.assertIn('<summary class="org-filters-summary">', self.page)
        self.assertIn("Organisation filters", self.page)
        self.assertIn('id="org-active-count"', self.page)
        # No ``open`` attribute: the block starts collapsed.
        self.assertNotIn('<details class="org-filters" id="org-filters" open', self.page)
        self.assertNotIn("Organisation</h2>", self.page)

    def test_every_unit_select_is_still_inside_the_details(self) -> None:
        start = self.page.index('id="org-filters"')
        block = self.page[start : self.page.index("</details>", start)]
        for select in (
            "filter-faculty",
            "filter-institute",
            "filter-unit",
            "filter-unit-type",
            "filter-unit-status",
        ):
            with self.subTest(select=select):
                self.assertIn(f'<select id="{select}">', block)
        self.assertIn('id="org-hint"', block)


class OrgFilterHarnessTests(unittest.TestCase):
    """The dashboard's own organisational filters, exercised offline in node."""

    def test_org_filter_harness_passes(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; the filter harness cannot run")
        result = subprocess.run(
            [node, str(HARNESS)],
            cwd=config.BASE_DIR,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("org filter guards: ok", result.stdout)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for backend/preview.py and the HTTP API."""

from __future__ import annotations

import base64
import io
import json
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from pathlib import Path
from unittest import mock

import requests

from backend import config
from backend import preview
from backend import storage as storage_module
from backend.models import HarvestRecord
from backend.preview import (
    ARCHIVE_UNSUPPORTED_REASON,
    MAX_GEOJSON_BYTES,
    MAX_GEOJSON_FEATURES,
    MAX_INNER_PDF_BYTES,
    MAX_INNER_XLSX_BYTES,
    MAX_TAR_BYTES,
    STRUCTURED_BYTE_LIMIT,
    TABULAR_BYTE_LIMIT,
    TEXT_BYTE_LIMIT,
    TIFF_HEADER_PREFIX_BYTES,
    PreviewError,
    _parse_notebook_bytes,
    _parse_structured_bytes,
    _parse_table_bytes,
    _parse_tiff_bytes,
    _parse_xlsx_bytes,
    build_preview,
    resolve_preview_spec,
    supported_preview_extensions,
    validate_preview_url,
)
from backend.server import create_server
from backend.storage import Storage

ZIP_URL = "https://zenodo.org/api/records/1/files/FigureData.zip"
CSV_URL = "https://zenodo.org/api/records/1/files/a.csv"
XLSX_URL = "https://zenodo.org/api/records/1/files/measurements.xlsx"
NOTEBOOK_URL = "https://zenodo.org/api/records/1/files/analysis.ipynb"
_XLSX_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _zip_bytes(files):
    """Build a real in-memory ZIP whose directory and members can be read."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _local_zip(payload):
    """Serve an in-memory ZIP through the module's HTTP Range plumbing."""

    def fake_range_file(url, size):
        return io.BytesIO(payload)

    return mock.patch.multiple(
        preview,
        _remote_file_size=mock.Mock(return_value=len(payload)),
        _HttpRangeFile=fake_range_file,
    )


def _local_archive(payload):
    """Serve an in-memory TAR: no Range plumbing, one bounded streamed read."""
    return mock.patch.multiple(
        preview,
        _remote_file_size=mock.Mock(return_value=len(payload)),
        _fetch_bytes=mock.Mock(return_value=(payload, False)),
    )


def _xlsx_column(index: int) -> str:
    """``0`` -> ``A``, ``25`` -> ``Z``, ``26`` -> ``AA`` (spreadsheet letters)."""
    letters = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _xlsx_bytes(grid, sheet_name="Data"):
    """Build a minimal single-sheet workbook the stdlib previewer can parse.

    ``None`` leaves a hole in a row (cell references keep later columns aligned),
    ``("inline", text)`` writes an inline string and ``("bool", value)`` a
    boolean cell, so every ``_xlsx_cell_text`` branch is covered.
    """
    shared, rows = [], []
    for row_index, line in enumerate(grid, start=1):
        cells = []
        for column_index, value in enumerate(line):
            if value is None:
                continue
            ref = _xlsx_column(column_index) + str(row_index)
            if isinstance(value, tuple) and value[0] == "inline":
                cells.append(
                    f'<c r="{ref}" t="inlineStr"><is><t>{value[1]}</t></is></c>'
                )
            elif isinstance(value, tuple) and value[0] == "bool":
                cells.append(f'<c r="{ref}" t="b"><v>{1 if value[1] else 0}</v></c>')
            elif isinstance(value, str):
                shared.append(value)
                cells.append(f'<c r="{ref}" t="s"><v>{len(shared) - 1}</v></c>')
            else:
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
        rows.append(f'<row r="{row_index}">' + "".join(cells) + "</row>")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as book:
        book.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{_XLSX_NS}"><sheets>'
            f'<sheet name="{sheet_name}" sheetId="1"/></sheets></workbook>',
        )
        book.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{_XLSX_NS}"><sheetData>'
            + "".join(rows)
            + "</sheetData></worksheet>",
        )
        if shared:
            items = "".join(f"<si><t>{text}</t></si>" for text in shared)
            book.writestr(
                "xl/sharedStrings.xml", f'<sst xmlns="{_XLSX_NS}">' + items + "</sst>"
            )
    return buffer.getvalue()


NOTEBOOK = {
    "cells": [
        {
            "cell_type": "markdown",
            "source": ["# Field survey\n", "\n", "Soil pH, in situ."],
        },
        {
            "cell_type": "code",
            "source": ["import numpy as np\n", "print(np.pi)"],
            "outputs": [],
        },
        {"cell_type": "code", "source": ""},
    ],
    "metadata": {"kernelspec": {"language": "python", "name": "python3"}},
    "nbformat": 4,
    "nbformat_minor": 5,
}


def _record() -> HarvestRecord:
    """One stored record whose file inventory is already cached."""
    return HarvestRecord(
        canonical_id="10.5281/zenodo.1",
        source_id="zenodo-1",
        source="zenodo",
        source_keys=["zenodo"],
        resource_type="dataset",
        title="Dataset with a previewable file",
        doi="10.5281/zenodo.1",
        publication_date="2026-01-02",
        file_summary={
            "count": 1,
            "total_bytes": 12,
            "total_human": "12 B",
            "extensions": [".csv"],
            "entries": [
                {
                    "key": "a.csv",
                    "size": 12,
                    "size_human": "12 B",
                    "ext": ".csv",
                    "url": CSV_URL,
                }
            ],
        },
    )


class PreviewValidationTests(unittest.TestCase):
    """SSRF guard and the declarative extension registry."""

    def test_ssrf_allow_list(self) -> None:
        for bad in (
            "http://zenodo.org/api/records/1/files/a.csv",
            "https://user:pass@zenodo.org/api/records/1/files/a.csv",
            "https://evil.com/a.csv",
            "",
        ):
            with self.subTest(url=bad):
                with self.assertRaises(PreviewError) as ctx:
                    validate_preview_url(bad)
                self.assertEqual(ctx.exception.status, 400)

        self.assertEqual(
            validate_preview_url("https://zenodo.org/records/1"),
            "https://zenodo.org/records/1",
        )
        self.assertEqual(
            validate_preview_url("https://infoscience.epfl.ch/entities/publication/1"),
            "https://infoscience.epfl.ch/entities/publication/1",
        )

    def test_resolve_preview_spec(self) -> None:
        cases = {
            "analysis.py": ("text", TEXT_BYTE_LIMIT),
            "pyproject.toml": ("text", TEXT_BYTE_LIMIT),
            "README.rst": ("text", TEXT_BYTE_LIMIT),
            "paper.pdf": ("pdf", MAX_INNER_PDF_BYTES),
            "data.csv": ("table", TABULAR_BYTE_LIMIT),
            "data.tsv": ("table", TABULAR_BYTE_LIMIT),
            "measurements.xlsx": ("xlsx", MAX_INNER_XLSX_BYTES),
            "analysis.ipynb": ("notebook", STRUCTURED_BYTE_LIMIT),
            "meta.json": ("structured", MAX_GEOJSON_BYTES),
            "map.geojson": ("structured", MAX_GEOJSON_BYTES),
            "archive.zip": ("zip", 0),
            # TAR archives are inspected whole under their own budget.
            "bundle.tar": ("tar", 0),
            "bundle.tar.gz": ("tar", 0),
            "bundle.tgz": ("tar", 0),
            "bundle.tar.bz2": ("tar", 0),
            "bundle.tbz2": ("tar", 0),
            "bundle.tar.xz": ("tar", 0),
            "bundle.txz": ("tar", 0),
            # Scientific rasters and media.
            "scene.tif": ("tiff", preview.MAX_TIFF_INLINE_BYTES),
            "scene.tiff": ("tiff", preview.MAX_TIFF_INLINE_BYTES),
            "anim.gif": ("image", preview.MAX_INNER_IMAGE_BYTES),
            "clip.mp4": ("video", 0),
            "clip.webm": ("video", 0),
            "clip.mov": ("video", 0),
            "Makefile": ("text", TEXT_BYTE_LIMIT),
            "docs/LICENSE": ("text", TEXT_BYTE_LIMIT),
            "Dockerfile": ("text", TEXT_BYTE_LIMIT),
            ".gitignore": ("text", TEXT_BYTE_LIMIT),
            "model.nc": ("unsupported", 0),
            "": ("unsupported", 0),
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(resolve_preview_spec(name), expected)

    def test_scientific_and_scripting_extensions_are_text(self) -> None:
        """Citation files, checksum logs and scripting sources read as plain text."""
        for name in (
            "CITATION.cff",
            "analysis.Rmd",
            "Program.cs",
            "pipeline.groovy",
            "run.tcl",
            "macro.ijm",
            "release.sha256",
            "Makefile.in",
            "failed.errors",
        ):
            with self.subTest(name=name):
                self.assertEqual(resolve_preview_spec(name), ("text", TEXT_BYTE_LIMIT))

    def test_molecular_structures_get_the_wider_text_budget(self) -> None:
        """XYZ/PDB/CIF stay text (the overlay draws them in 3D) but read 1 MB."""
        for name in ("trajectory.xyz", "protein.pdb", "structure.cif"):
            with self.subTest(name=name):
                self.assertEqual(
                    resolve_preview_spec(name), ("text", STRUCTURED_BYTE_LIMIT)
                )

    def test_supported_preview_extensions(self) -> None:
        extensions = supported_preview_extensions()
        for token in (
            ".py",
            ".pdf",
            ".csv",
            ".tsv",
            ".xlsx",
            ".ipynb",
            ".zip",
            ".tar.gz",
            ".tgz",
            ".tar.bz2",
            ".tar.xz",
            ".tif",
            ".tiff",
            ".gif",
            ".mp4",
            ".webm",
            ".mov",
            ".cff",
            ".cif",
            ".pdb",
            "makefile",
            "license",
        ):
            self.assertIn(token, extensions)
        self.assertNotIn(".nc", extensions)
        self.assertEqual(extensions, sorted(extensions))


class ByteParserTests(unittest.TestCase):
    """The shared parsers used by direct files and extracted ZIP members."""

    def test_table_bytes(self) -> None:
        payload = _parse_table_bytes(
            b"name,value\nalpha,1\nbeta,2\n", False, ".csv"
        )
        self.assertEqual(payload["kind"], "table")
        self.assertEqual(payload["columns"], ["name", "value"])
        self.assertEqual(payload["rows"], [["alpha", "1"], ["beta", "2"]])
        self.assertEqual(payload["row_count_shown"], 2)

    def test_tsv_bytes(self) -> None:
        payload = _parse_table_bytes(b"a\tb\n1\t2\n", False, ".tsv")
        self.assertEqual(payload["columns"], ["a", "b"])
        self.assertEqual(payload["rows"], [["1", "2"]])

    def test_truncated_table_drops_incomplete_line(self) -> None:
        payload = _parse_table_bytes(b"a,b\n1,2\n9", True, ".csv")
        self.assertEqual(payload["rows"], [["1", "2"]])
        self.assertTrue(payload["truncated"])

    def test_headerless_table_gets_synthetic_columns(self) -> None:
        payload = _parse_table_bytes(
            b"1901200000000,8.3321e-09\n1901200000001,8.4\n", False, ".csv"
        )
        self.assertTrue(payload["headerless"])
        self.assertEqual(payload["columns"], ["Col 1", "Col 2"])
        self.assertEqual(
            payload["rows"],
            [["1901200000000", "8.3321e-09"], ["1901200000001", "8.4"]],
        )

    def test_text_header_is_not_mistaken_for_data(self) -> None:
        payload = _parse_table_bytes(b"site,value\nA,1.5\n", False, ".csv")
        self.assertFalse(payload["headerless"])
        self.assertEqual(payload["columns"], ["site", "value"])

    def test_blank_header_cells_get_column_names(self) -> None:
        """Trailing empty headers keep a name, so no view renders a blank line."""
        payload = _parse_table_bytes(
            b"Unit: Chemical shift (ppm),,\n1.2,3.4,5.6\n", False, ".csv"
        )
        self.assertEqual(
            payload["columns"], ["Unit: Chemical shift (ppm)", "Col 2", "Col 3"]
        )
        self.assertFalse(payload["headerless"])
        self.assertEqual(payload["rows"], [["1.2", "3.4", "5.6"]])

    def test_whitespace_header_cell_gets_a_column_name(self) -> None:
        payload = _parse_table_bytes(b"a,   ,c\n1,2,3\n", False, ".csv")
        self.assertEqual(payload["columns"], ["a", "Col 2", "c"])

    def test_xlsx_blank_header_cells_get_column_names(self) -> None:
        payload = _parse_xlsx_bytes(
            _xlsx_bytes(
                [["Unit: Chemical shift (ppm)", None, None], [1.2, 3.4, 5.6]]
            ),
            False,
        )
        self.assertEqual(
            payload["columns"], ["Unit: Chemical shift (ppm)", "Col 2", "Col 3"]
        )
        self.assertEqual(payload["rows"], [["1.2", "3.4", "5.6"]])

    def test_exactly_max_rows_is_reported_complete(self) -> None:
        body = "a,b\n" + "".join(f"{index},{index * 2}\n" for index in range(100))
        payload = _parse_table_bytes(body.encode("utf-8"), False, ".csv")
        self.assertEqual(payload["row_count_shown"], 100)
        self.assertFalse(payload["truncated"])

    def test_one_row_past_the_cap_is_truncated(self) -> None:
        body = "a,b\n" + "".join(f"{index},{index * 2}\n" for index in range(101))
        payload = _parse_table_bytes(body.encode("utf-8"), False, ".csv")
        self.assertEqual(payload["row_count_shown"], 100)
        self.assertTrue(payload["truncated"])

    def test_xlsx_workbook_is_parsed_without_dependencies(self) -> None:
        raw = _xlsx_bytes(
            [
                ["site", "pH", "sampled"],
                ["A", 7.1, ("bool", True)],
                [None, 6.8, ("bool", False)],
                [("inline", "C"), None, 7.0],
            ],
            sheet_name="Measurements",
        )
        payload = _parse_xlsx_bytes(raw, False)
        self.assertEqual(payload["kind"], "table")
        self.assertEqual(payload["sheet_name"], "Measurements")
        self.assertEqual(payload["columns"], ["site", "pH", "sampled"])
        self.assertEqual(
            payload["rows"],
            [["A", "7.1", "TRUE"], ["", "6.8", "FALSE"], ["C", "", "7.0"]],
        )
        self.assertFalse(payload["headerless"])

    def test_xlsx_headerless_sheet_keeps_first_row(self) -> None:
        payload = _parse_xlsx_bytes(_xlsx_bytes([[1, 2], [3, 4]]), False)
        self.assertTrue(payload["headerless"])
        self.assertEqual(payload["columns"], ["Col 1", "Col 2"])
        self.assertEqual(payload["rows"], [["1", "2"], ["3", "4"]])

    def test_corrupt_xlsx_degrades_to_a_reason(self) -> None:
        payload = _parse_xlsx_bytes(b"definitely not a workbook", False)
        self.assertEqual(payload["kind"], "unsupported")
        self.assertIn("spreadsheet", payload["reason"].lower())

    def test_notebook_bytes_become_markdown(self) -> None:
        payload = _parse_notebook_bytes(json.dumps(NOTEBOOK).encode("utf-8"), False)
        self.assertEqual(payload["kind"], "text")
        self.assertEqual(payload["format"], "markdown")
        self.assertIn("# Field survey", payload["content"])
        self.assertIn("```python\nimport numpy as np\nprint(np.pi)\n```", payload["content"])
        self.assertEqual(payload["content"].count("```"), 2)

    def test_notebook_language_fallback_and_fallback_payload(self) -> None:
        notebook = {"cells": [{"cell_type": "raw", "source": "plain output"}]}
        payload = _parse_notebook_bytes(json.dumps(notebook).encode("utf-8"), False)
        self.assertIn("```\nplain output\n```", payload["content"])

        broken = _parse_notebook_bytes(b"not json at all", False)
        self.assertEqual(broken["format"], "markdown")
        self.assertEqual(broken["content"], "not json at all")

    def test_structured_json_and_geojson(self) -> None:
        json_payload = _parse_structured_bytes(b'{"a": 1}', False)
        self.assertEqual(json_payload["kind"], "json")
        self.assertIn('"a": 1', json_payload["content"])

        geojson = b'{"type": "FeatureCollection", "features": []}'
        self.assertEqual(
            _parse_structured_bytes(geojson, False)["kind"], "geojson"
        )

        text = _parse_structured_bytes(b"{not json", False)
        self.assertEqual(text["kind"], "text")

    def test_json_extension_with_geojson_bodies_renders_a_map(self) -> None:
        """A ``.json`` file usually carries GeoJSON: the body decides, not the name.

        Repository records routinely ship ``sites.json`` instead of
        ``sites.geojson``; classifying those as raw text would hide the map.
        """
        cases = {
            "FeatureCollection": b'{"type": "FeatureCollection", "features": []}',
            "Feature": b'{"type": "Feature", "geometry": null, "properties": {}}',
            "GeometryCollection": b'{"type": "GeometryCollection", "geometries": []}',
        }
        for geo_type, raw in cases.items():
            with self.subTest(geo_type=geo_type):
                payload = _parse_structured_bytes(raw, False, ".json")
                self.assertEqual(payload["kind"], "geojson")
                self.assertEqual(payload["geojson"]["type"], geo_type)

        plain = _parse_structured_bytes(
            b'{"type": "dataset", "items": []}', False, ".json"
        )
        self.assertEqual(plain["kind"], "json")


class ZipMemberTests(unittest.TestCase):
    """Central-directory listing and single-member extraction, all local."""

    FILES = {
        "FigureData/Figure3/a_pH11.csv": b"time,pH\n0,7.1\n1,7.0\n",
        "code/plot.py": b"print('hello')\n",
        "docs/report.pdf": b"%PDF-1.4 fake pdf bytes",
        "img/logo.png": b"\x89PNG\r\n\x1a\nfake",
        "tables/measurements.xlsx": _xlsx_bytes(
            [["site", "pH"], ["A", 7.1], ["B", 6.8]]
        ),
        "notebooks/analysis.ipynb": json.dumps(NOTEBOOK).encode("utf-8"),
        #: GeoJSON detection is content-based, so the ``.json`` suffix must not
        #: matter: both members below have to reach the Leaflet map path.
        "maps/sites.geojson": b'{"type": "FeatureCollection", "features": []}',
        "maps/sites.json": (
            b'{"type": "FeatureCollection", "features": [{"type": "Feature"}]}'
        ),
        "archives/nested.zip": _zip_bytes({"inner.csv": b"a,b\n1,2\n"}),
        "archives/raw.tar.gz": b"\x1f\x8b\x08\x00fake gzip bytes",
    }

    def setUp(self) -> None:
        self.payload = _zip_bytes(self.FILES)

    def test_central_directory_listing(self) -> None:
        with _local_zip(self.payload):
            payload = build_preview(ZIP_URL, "FigureData.zip")
        self.assertEqual(payload["kind"], "zip")
        self.assertEqual(payload["entry_count"], len(self.FILES))
        names = {entry["name"] for entry in payload["entries"]}
        self.assertIn("FigureData/Figure3/a_pH11.csv", names)
        self.assertIn("docs/report.pdf", names)
        by_name = {entry["name"]: entry for entry in payload["entries"]}
        self.assertEqual(by_name["code/plot.py"]["ext"], ".py")
        self.assertTrue(by_name["code/plot.py"]["size_human"])
        self.assertTrue(by_name["code/plot.py"]["previewable"])
        self.assertFalse(by_name["archives/nested.zip"]["previewable"])

    def test_csv_member_is_parsed_as_table(self) -> None:
        with _local_zip(self.payload):
            payload = build_preview(
                ZIP_URL, "FigureData.zip", inner="FigureData/Figure3/a_pH11.csv"
            )
        self.assertEqual(payload["kind"], "table")
        self.assertEqual(payload["columns"], ["time", "pH"])
        self.assertEqual(payload["rows"], [["0", "7.1"], ["1", "7.0"]])
        self.assertEqual(payload["inner_path"], "FigureData/Figure3/a_pH11.csv")

    def test_code_member_is_rendered_as_text(self) -> None:
        with _local_zip(self.payload):
            payload = build_preview(ZIP_URL, "FigureData.zip", inner="code/plot.py")
        self.assertEqual(payload["kind"], "text")
        self.assertIn("print('hello')", payload["content"])
        self.assertEqual(payload["inner_path"], "code/plot.py")

    def test_pdf_member_is_base64_inlined(self) -> None:
        with _local_zip(self.payload):
            payload = build_preview(ZIP_URL, "FigureData.zip", inner="docs/report.pdf")
        self.assertEqual(payload["kind"], "pdf")
        self.assertTrue(payload["from_zip"])
        self.assertEqual(payload["inner_path"], "docs/report.pdf")
        self.assertEqual(
            base64.b64decode(payload["pdf_base64"]),
            self.FILES["docs/report.pdf"],
        )

    def test_image_member_becomes_data_uri(self) -> None:
        with _local_zip(self.payload):
            payload = build_preview(ZIP_URL, "FigureData.zip", inner="img/logo.png")
        self.assertEqual(payload["kind"], "image")
        self.assertTrue(payload["image_url"].startswith("data:image/png;base64,"))
        self.assertTrue(payload["from_zip"])


    def test_xlsx_member_is_parsed_as_table(self) -> None:
        with _local_zip(self.payload):
            payload = build_preview(
                ZIP_URL, "FigureData.zip", inner="tables/measurements.xlsx"
            )
        self.assertEqual(payload["kind"], "table")
        self.assertEqual(payload["columns"], ["site", "pH"])
        self.assertEqual(payload["rows"], [["A", "7.1"], ["B", "6.8"]])
        self.assertEqual(payload["inner_path"], "tables/measurements.xlsx")

    def test_notebook_member_renders_as_markdown(self) -> None:
        with _local_zip(self.payload):
            payload = build_preview(
                ZIP_URL, "FigureData.zip", inner="notebooks/analysis.ipynb"
            )
        self.assertEqual(payload["kind"], "text")
        self.assertEqual(payload["format"], "markdown")
        self.assertIn("```python", payload["content"])

    def test_geojson_member_renders_through_the_map_path(self) -> None:
        """A ``.geojson`` member is parsed, never dumped as raw JSON text."""
        with _local_zip(self.payload):
            payload = build_preview(
                ZIP_URL, "FigureData.zip", inner="maps/sites.geojson"
            )
        self.assertEqual(payload["kind"], "geojson")
        self.assertEqual(payload["geojson"]["type"], "FeatureCollection")
        self.assertEqual(payload["inner_path"], "maps/sites.geojson")

    def test_json_member_with_a_feature_collection_renders_a_map(self) -> None:
        """Archives often name GeoJSON ``sites.json``: detect it from the body."""
        with _local_zip(self.payload):
            payload = build_preview(
                ZIP_URL, "FigureData.zip", inner="maps/sites.json"
            )
        self.assertEqual(payload["kind"], "geojson")
        self.assertEqual(payload["geojson"]["features"], [{"type": "Feature"}])
        self.assertEqual(payload["inner_path"], "maps/sites.json")

    def test_nested_archive_members_report_the_archive_reason(self) -> None:
        for inner in ("archives/nested.zip", "archives/raw.tar.gz"):
            with self.subTest(inner=inner), _local_zip(self.payload):
                payload = build_preview(ZIP_URL, "FigureData.zip", inner=inner)
                preview._remote_file_size.assert_not_called()
            self.assertEqual(payload["kind"], "unsupported")
            self.assertEqual(payload["reason"], ARCHIVE_UNSUPPORTED_REASON)


    def test_missing_member_is_404(self) -> None:
        with _local_zip(self.payload):
            with self.assertRaises(PreviewError) as ctx:
                build_preview(ZIP_URL, "FigureData.zip", inner="data/missing.csv")
        self.assertEqual(ctx.exception.status, 404)

    def test_directory_entry_is_404(self) -> None:
        with self.assertRaises(PreviewError) as ctx:
            build_preview(ZIP_URL, "FigureData.zip", inner="FigureData/")
        self.assertEqual(ctx.exception.status, 404)

    def test_unsupported_member_never_opens_the_archive(self) -> None:
        with _local_zip(self.payload):
            payload = build_preview(ZIP_URL, "FigureData.zip", inner="model.nc")
            preview._remote_file_size.assert_not_called()
        self.assertEqual(payload["kind"], "unsupported")
        self.assertEqual(payload["inner_path"], "model.nc")

    def test_oversized_member_is_413(self) -> None:
        with _local_zip(self.payload), mock.patch.object(
            preview, "MAX_ZIP_MEMBER_BYTES", 4
        ):
            with self.assertRaises(PreviewError) as ctx:
                build_preview(ZIP_URL, "FigureData.zip", inner="code/plot.py")
        self.assertEqual(ctx.exception.status, 413)


class DirectPreviewTests(unittest.TestCase):
    """Direct URLs dispatch through the same registry: images stay hot-linked,
    PDFs are fetched once under their byte budget."""

    def test_image_is_hot_linked(self) -> None:
        self.assertEqual(
            build_preview("https://zenodo.org/api/records/1/files/p.png", "p.png"),
            {
                "kind": "image",
                "image_url": "https://zenodo.org/api/records/1/files/p.png",
            },
        )

    def test_direct_pdf_is_inlined_as_base64(self) -> None:
        """Zenodo serves /content as an attachment: an iframe would download it."""
        pdf_url = "https://zenodo.org/api/records/1/files/paper.pdf"
        raw = b"%PDF-1.4 fake pdf bytes"
        with mock.patch.object(
            preview, "_fetch_bytes", return_value=(raw, False)
        ) as fetch:
            payload = build_preview(pdf_url, "paper.pdf")
        fetch.assert_called_once_with(pdf_url, MAX_INNER_PDF_BYTES)
        self.assertEqual(payload["kind"], "pdf")
        self.assertEqual(base64.b64decode(payload["content_base64"]), raw)
        self.assertEqual(payload["byte_size"], len(raw))
        self.assertNotIn("pdf_url", payload)

    def test_oversized_direct_pdf_degrades_to_a_notice(self) -> None:
        with mock.patch.object(
            preview, "_fetch_bytes", return_value=(b"%PDF-" + b"x" * 64, True)
        ):
            payload = build_preview(
                "https://zenodo.org/api/records/1/files/paper.pdf", "paper.pdf"
            )
        self.assertEqual(payload["kind"], "unsupported")
        self.assertEqual(
            payload["reason"],
            "PDF exceeds the 8 MB inline preview limit — download original to view",
        )

    def test_direct_json_with_a_feature_collection_becomes_geojson(self) -> None:
        """A top-level ``.json`` download reaches the map without a ``.geojson`` name."""
        url = "https://zenodo.org/api/records/1/files/sites.json"
        raw = b'{"type": "FeatureCollection", "features": [{"type": "Feature"}]}'
        with mock.patch.object(preview, "_fetch_bytes", return_value=(raw, False)):
            payload = build_preview(url, "sites.json")
        self.assertEqual(payload["kind"], "geojson")
        self.assertEqual(payload["geojson"]["type"], "FeatureCollection")
        self.assertNotIn("content", payload)

    def test_text_and_table_dispatch(self) -> None:
        code_url = "https://zenodo.org/api/records/1/files/code.py"
        with mock.patch.object(
            preview, "_fetch_bytes", return_value=(b"print(1)\n", False)
        ):
            payload = build_preview(code_url, "code.py")
        self.assertEqual(payload["kind"], "text")
        self.assertIn("print(1)", payload["content"])

        with mock.patch.object(
            preview, "_fetch_bytes", return_value=(b"a,b\n1,2\n", False)
        ):
            table = build_preview(CSV_URL, "a.csv")
        self.assertEqual(table["kind"], "table")
        self.assertEqual(table["columns"], ["a", "b"])

    def test_xlsx_and_notebook_dispatch(self) -> None:
        with mock.patch.object(
            preview,
            "_fetch_bytes",
            return_value=(_xlsx_bytes([["site", "pH"], ["A", 7.1]]), False),
        ):
            book = build_preview(XLSX_URL, "measurements.xlsx")
        self.assertEqual(book["kind"], "table")
        self.assertEqual(book["columns"], ["site", "pH"])
        self.assertEqual(book["rows"], [["A", "7.1"]])

        with mock.patch.object(
            preview,
            "_fetch_bytes",
            return_value=(json.dumps(NOTEBOOK).encode("utf-8"), False),
        ):
            notebook = build_preview(NOTEBOOK_URL, "analysis.ipynb")
        self.assertEqual(notebook["kind"], "text")
        self.assertEqual(notebook["format"], "markdown")
        self.assertIn("# Field survey", notebook["content"])

    def test_direct_archives_are_reported_without_fetching(self) -> None:
        """Formats with no readable member table are never downloaded."""
        for name in ("bundle.rar", "bundle.7z", "bundle.xz"):
            with self.subTest(name=name), mock.patch.object(
                preview, "_fetch_bytes"
            ) as fetch:
                payload = build_preview(
                    f"https://zenodo.org/api/records/1/files/{name}", name
                )
                fetch.assert_not_called()
            self.assertEqual(payload["kind"], "unsupported")
            self.assertEqual(payload["reason"], ARCHIVE_UNSUPPORTED_REASON)

    def test_unsupported_extension(self) -> None:
        payload = build_preview(
            "https://zenodo.org/api/records/1/files/model.nc", "model.nc"
        )
        self.assertEqual(payload["kind"], "unsupported")
        self.assertIn("Binary scientific format", payload["reason"])



class PreviewBudgetMetadataTests(unittest.TestCase):
    """Truncated payloads carry the byte budget the viewer banner displays."""

    def test_preview_timeout_fails_fast(self) -> None:
        """A stalled Zenodo file server must not freeze the modal for two minutes."""
        self.assertEqual(preview.PREVIEW_TIMEOUT, 30)

    def test_truncated_text_reports_byte_limit(self) -> None:
        code_url = "https://zenodo.org/api/records/1/files/code.py"
        with mock.patch.object(
            preview, "_fetch_bytes", return_value=(b"print(1)\n", True)
        ):
            payload = build_preview(code_url, "code.py")
        self.assertEqual(payload["kind"], "text")
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["byte_limit"], TEXT_BYTE_LIMIT)

    def test_truncated_table_reports_byte_limit(self) -> None:
        with mock.patch.object(
            preview, "_fetch_bytes", return_value=(b"a,b\n1,2\n", True)
        ):
            payload = build_preview(CSV_URL, "a.csv")
        self.assertEqual(payload["kind"], "table")
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["byte_limit"], TABULAR_BYTE_LIMIT)

    def test_complete_payload_reports_no_byte_limit(self) -> None:
        """Nothing was dropped, so there is no budget to explain in the banner."""
        with mock.patch.object(
            preview, "_fetch_bytes", return_value=(b"a,b\n1,2\n", False)
        ):
            payload = build_preview(CSV_URL, "a.csv")
        self.assertFalse(payload["truncated"])
        self.assertNotIn("byte_limit", payload)

    def test_truncated_geojson_flags_the_map_limit(self) -> None:
        geojson_url = "https://zenodo.org/api/records/1/files/map.geojson"
        partial = b'{"type": "FeatureCollection", "features": [{"type": "Feature",'
        with mock.patch.object(
            preview, "_fetch_bytes", return_value=(partial, True)
        ):
            payload = build_preview(geojson_url, "map.geojson")
        self.assertEqual(payload["kind"], "text")
        self.assertTrue(payload["truncated"])
        self.assertTrue(payload["geojson_truncated"])
        self.assertEqual(payload["byte_limit"], MAX_GEOJSON_BYTES)

    def test_truncated_json_is_not_flagged_as_geojson(self) -> None:
        json_url = "https://zenodo.org/api/records/1/files/meta.json"
        with mock.patch.object(
            preview, "_fetch_bytes", return_value=(b'{"a": 1,', True)
        ):
            payload = build_preview(json_url, "meta.json")
        self.assertEqual(payload["kind"], "text")
        self.assertTrue(payload["truncated"])
        self.assertNotIn("geojson_truncated", payload)

    def test_truncated_zip_member_reports_byte_limit(self) -> None:
        archive = _zip_bytes({"code/plot.py": b"print('hello')\n" * 4})
        with mock.patch.dict(preview.PREVIEW_REGISTRY, {".py": ("text", 16)}):
            with _local_zip(archive):
                payload = build_preview(
                    ZIP_URL, "FigureData.zip", inner="code/plot.py"
                )
        self.assertEqual(payload["kind"], "text")
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["byte_limit"], 16)
        self.assertEqual(payload["inner_path"], "code/plot.py")

    def test_truncated_geojson_member_flags_the_map_limit(self) -> None:
        partial = b'{"type": "FeatureCollection", "features": [{"type": "Feature",'
        archive = _zip_bytes({"maps/site.geojson": partial})
        with mock.patch.dict(preview.PREVIEW_REGISTRY, {".geojson": ("structured", 16)}):
            with _local_zip(archive):
                payload = build_preview(
                    ZIP_URL, "FigureData.zip", inner="maps/site.geojson"
                )
        self.assertEqual(payload["kind"], "text")
        self.assertTrue(payload["truncated"])
        self.assertTrue(payload["geojson_truncated"])
        self.assertEqual(payload["byte_limit"], 16)


class FetchBytesTests(unittest.TestCase):
    """`_fetch_bytes` sends its Range budget through the pooled session."""

    class _FakeResponse:
        status_code = 206

        def __init__(self, chunks):
            self._chunks = chunks
            self.headers = {"Content-Range": "bytes 0-4/10"}
            self.closed = False

        def iter_content(self, chunk_size=65536):
            for chunk in self._chunks:
                yield chunk

        def raise_for_status(self):
            return None

        def close(self):
            self.closed = True

    def test_range_budget_truncates_through_shared_session(self) -> None:
        response = self._FakeResponse([b"abc", b"de"])
        with mock.patch.object(
            preview.HTTP_SESSION, "get", return_value=response
        ) as session_get:
            raw, truncated = preview._fetch_bytes(CSV_URL, 4)

        self.assertEqual(raw, b"abcd")
        self.assertTrue(truncated)
        self.assertTrue(response.closed)
        self.assertEqual(session_get.call_args.args[0], CSV_URL)
        headers = session_get.call_args.kwargs["headers"]
        self.assertEqual(headers["Range"], "bytes=0-4")
        self.assertEqual(headers["Accept-Encoding"], "identity")

    def test_stale_keep_alive_socket_is_retried_once(self) -> None:
        """A dead pooled socket must not surface as HTTP 502."""
        response = self._FakeResponse([b"xy", b"z"])
        stale = requests.ConnectionError(
            "('Connection aborted.', "
            "RemoteDisconnected('Remote end closed connection without response'))"
        )
        with mock.patch.object(
            preview.HTTP_SESSION, "get", side_effect=[stale, response]
        ) as session_get, mock.patch.object(
            preview.HTTP_SESSION, "close"
        ) as session_close:
            raw, truncated = preview._fetch_bytes(CSV_URL, 8)

        self.assertEqual(raw, b"xyz")
        self.assertFalse(truncated)
        self.assertEqual(session_get.call_count, 2)
        session_close.assert_called_once()
        # The retry keeps the exact same request (Range budget included).
        self.assertEqual(
            session_get.call_args_list[0], session_get.call_args_list[1]
        )

    def test_retry_policy_never_re_downloads_a_stream(self) -> None:
        """A read retry would silently restart a 25 MB transfer from byte 0."""
        self.assertEqual(preview.RETRY_POLICY.read, 0)
        self.assertGreaterEqual(preview.RETRY_POLICY.connect, 1)

    def test_stream_cut_mid_transfer_keeps_what_arrived(self) -> None:
        """IncompleteRead after megabytes becomes a partial preview, not a 502."""

        class _CutResponse(self._FakeResponse):
            def iter_content(self, chunk_size=65536):
                yield b"abc"
                raise requests.exceptions.ChunkedEncodingError("cut mid-stream")

        response = _CutResponse([])
        with mock.patch.object(preview.HTTP_SESSION, "get", return_value=response):
            raw, truncated = preview._fetch_bytes(CSV_URL, 1024)

        self.assertEqual(raw, b"abc")
        self.assertTrue(truncated)
        self.assertTrue(response.closed)

    def test_stream_cut_before_any_byte_raises_502(self) -> None:
        class _DeadResponse(self._FakeResponse):
            def iter_content(self, chunk_size=65536):
                raise requests.exceptions.ChunkedEncodingError("no data at all")

        response = _DeadResponse([])
        with mock.patch.object(preview.HTTP_SESSION, "get", return_value=response):
            with self.assertRaises(PreviewError) as ctx:
                preview._fetch_bytes(CSV_URL, 1024)

        self.assertEqual(ctx.exception.status, 502)
        self.assertTrue(response.closed)

    def test_wall_clock_deadline_stops_a_trickling_stream(self) -> None:
        """Per-read timeouts never fire on a trickle: the loop budget does."""
        response = self._FakeResponse([b"aa", b"bb", b"cc"])
        clock = [0.0, 1.0, 25.0]  # deadline, after chunk 1, after chunk 2
        with mock.patch.object(
            preview.HTTP_SESSION, "get", return_value=response
        ), mock.patch.object(
            preview.time, "monotonic", side_effect=lambda: clock.pop(0)
        ):
            raw, truncated = preview._fetch_bytes(CSV_URL, 1024)

        self.assertEqual(raw, b"aabb")
        self.assertTrue(truncated)
        self.assertTrue(response.closed)


class ApiServerTests(unittest.TestCase):
    """Live HTTP round-trips against an ephemeral server and a temporary DB."""

    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.storage = Storage(
            db_path=root / "harvester.db", mirror_path=root / "dataset_cache.json"
        )
        self.storage.upsert_records([_record()])
        self.storage_patch = mock.patch.object(
            storage_module, "_default_storage", self.storage
        )
        self.storage_patch.start()
        self.server = create_server("127.0.0.1", 0)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.storage_patch.stop()
        self.storage.close()
        self.tempdir.cleanup()

    def _get(self, path: str):
        try:
            with urllib.request.urlopen(self.base + path, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8")
            return error.code, json.loads(body) if body else {}

    def test_data_filters_logs_and_status(self) -> None:
        status, data = self._get("/api/data")
        self.assertEqual(status, 200)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["items"][0]["title"], _record().title)
        self.assertIn(".pdf", data["preview_extensions"])
        self.assertIn("makefile", data["preview_extensions"])
        # The overlay's clickability comes from this list: new formats must ship.
        for token in (".tar.gz", ".tbz2", ".txz", ".tif", ".gif", ".mp4", ".cif"):
            self.assertIn(token, data["preview_extensions"])

        status, filters = self._get("/api/filters")
        self.assertEqual(status, 200)
        self.assertTrue(filters["filters"])
        self.assertIn(".py", filters["preview_extensions"])
        self.assertEqual(filters["default"], "dataset")

        status, logs = self._get("/api/logs?since=0")
        self.assertEqual(status, 200)
        self.assertIn("cursor", logs)
        self.assertIsInstance(logs["entries"], list)

        status, info = self._get("/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(info["records"], 1)
        self.assertTrue(info["version"])

    def test_data_carries_the_source_partition_of_the_whole_store(self) -> None:
        """The UI's ``Database`` line comes from here, so it must match SQLite."""
        self.storage.upsert_records(
            [
                HarvestRecord(
                    canonical_id="infoscience-20.500.14299/5",
                    source="infoscience",
                    source_keys=["infoscience"],
                    title="Infoscience only",
                ),
                HarvestRecord(
                    canonical_id="10.5281/zenodo.2",
                    source="infoscience",
                    source_keys=["infoscience", "zenodo"],
                    title="Merged in both",
                ),
            ]
        )
        status, data = self._get("/api/data")
        self.assertEqual(status, 200)
        partition = data["partition"]
        self.assertEqual(partition["stored_total"], data["count"])
        self.assertEqual(data["count"], 3)
        self.assertEqual(partition["zenodo_only"], 1)
        self.assertEqual(partition["infoscience_only"], 1)
        self.assertEqual(partition["merged_both"], 1)
        self.assertEqual(partition["other_or_unknown"], 0)
        self.assertEqual(partition["zenodo_total"], 2)
        self.assertEqual(partition["infoscience_total"], 2)

    def test_unknown_endpoint_is_404(self) -> None:
        status, payload = self._get("/api/nope")
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"], "unknown endpoint")

    def test_favicon_is_served_as_a_real_icon(self) -> None:
        """``GET /favicon.ico`` streams ``assets/icon.ico``: no 404, no empty 204."""
        with urllib.request.urlopen(
            self.base + "/favicon.ico", timeout=10
        ) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "image/x-icon")
            body = response.read()
        self.assertTrue(body.startswith(b"\x00\x00\x01\x00"))  # ICONDIR magic
        self.assertEqual(
            body, (config.BASE_DIR / "assets" / "icon.ico").read_bytes()
        )

    def test_preview_rejects_invalid_requests(self) -> None:
        status, payload = self._get("/api/preview")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "preview rejected")

        rejected = urllib.parse.quote("https://evil.com/a.csv")
        status, _ = self._get("/api/preview?url=" + rejected)
        self.assertEqual(status, 400)

    def test_preview_serves_zip_member_and_reports_missing(self) -> None:
        payload = _zip_bytes({"data/a.csv": b"x,y\n1,2\n3,4\n"})
        query = urllib.parse.urlencode(
            {"url": ZIP_URL, "name": "FigureData.zip", "inner": "data/a.csv"}
        )
        missing = urllib.parse.urlencode(
            {
                "url": ZIP_URL,
                "name": "FigureData.zip",
                "inner": "data/missing.csv",
            }
        )
        with _local_zip(payload):
            status, body = self._get("/api/preview?" + query)
            self.assertEqual(status, 200)
            self.assertEqual(body["kind"], "table")
            self.assertEqual(body["inner_path"], "data/a.csv")
            self.assertEqual(body["columns"], ["x", "y"])
            self.assertEqual(body["rows"], [["1", "2"], ["3", "4"]])

            status, body = self._get("/api/preview?" + missing)
        self.assertEqual(status, 404)
        self.assertIn("not found", body["detail"])

    def test_record_files_validation_and_cached_inventory(self) -> None:
        status, _ = self._get("/api/record-files")
        self.assertEqual(status, 400)

        status, _ = self._get("/api/record-files?id=unknown")
        self.assertEqual(status, 404)

        record_id = urllib.parse.quote("10.5281/zenodo.1")
        status, payload = self._get("/api/record-files?id=" + record_id)
        self.assertEqual(status, 200)
        self.assertEqual(payload["canonical_id"], "10.5281/zenodo.1")
        self.assertEqual(payload["file_summary"]["entries"][0]["key"], "a.csv")


def _tar_bytes(files, mode="w:gz"):
    """Build a real in-memory TAR archive the previewer can stream."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _packbits_encode(data):
    """Literal-run PackBits stream: enough to exercise the decoder."""
    out = bytearray()
    for start in range(0, len(data), 128):
        chunk = data[start:start + 128]
        out.append(len(chunk) - 1)
        out.extend(chunk)
    return bytes(out)


def _tiff_bytes(
    pixels,
    width,
    height,
    bits=(8, 8, 8),
    compression=1,
    photometric=2,
    extra_tags=(),
):
    """Hand-build a little-endian TIFF with one strip of ``pixels``."""
    endian = "<"
    channels = len(bits)
    if compression == 1:
        strip = pixels
    elif compression == 32773:
        strip = _packbits_encode(pixels)
    else:
        strip = zlib.compress(pixels)
    tags = [
        (256, 4, [width]),
        (257, 4, [height]),
        (258, 3, list(bits)),
        (259, 3, [compression]),
        (262, 3, [photometric]),
        (273, 4, [0]),
        (277, 3, [channels]),
        (278, 4, [height]),
        (279, 4, [len(strip)]),
        (284, 3, [1]),
    ]
    tags.extend(extra_tags)
    tags.sort(key=lambda entry: entry[0])

    ifd_size = 2 + 12 * len(tags) + 4
    extra = bytearray()
    entries = bytearray()
    strip_position = 0
    for position, (tag, field_type, values) in enumerate(tags):
        if tag == 273:
            strip_position = position
        code = {3: "H", 4: "I", 12: "d"}[field_type]
        raw = struct.pack(endian + code * len(values), *values)
        if len(raw) <= 4:
            value_bytes = raw.ljust(4, b"\x00")
        else:
            value_bytes = struct.pack(endian + "I", 8 + ifd_size + len(extra))
            extra.extend(raw)
            if len(extra) % 2:
                extra.append(0)
        entries.extend(struct.pack(endian + "HHI", tag, field_type, len(values)))
        entries.extend(value_bytes)

    strip_offset = 8 + ifd_size + len(extra)
    entries[strip_position * 12 + 8:strip_position * 12 + 12] = struct.pack(
        endian + "I", strip_offset
    )
    header = b"II" + struct.pack(endian + "HI", 42, 8)
    ifd = struct.pack(endian + "H", len(tags)) + bytes(entries) + struct.pack(
        endian + "I", 0
    )
    return header + ifd + bytes(extra) + strip


def _png_raster(payload):
    """Decode the PNG data URI of a TIFF payload into ``(w, h, type, rows)``."""
    encoded = payload["image_url"].split(",", 1)[1]
    raw = base64.b64decode(encoded)
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise AssertionError("payload is not a PNG")
    width, height, _depth, colour_type = struct.unpack(">IIBB", raw[16:26])
    channels = {0: 1, 2: 3, 4: 2, 6: 4}[colour_type]
    idat = b""
    index = 8
    while index < len(raw):
        length = struct.unpack(">I", raw[index:index + 4])[0]
        tag = raw[index + 4:index + 8]
        if tag == b"IDAT":
            idat += raw[index + 8:index + 8 + length]
        index += 12 + length
    data = zlib.decompress(idat)
    stride = width * channels
    rows = [
        data[row * (stride + 1) + 1:(row + 1) * (stride + 1)] for row in range(height)
    ]
    return width, height, colour_type, rows


class TarArchiveTests(unittest.TestCase):
    """TAR listing and member extraction: same payload as ZIP, no Range reads."""

    TAR_URL = "https://zenodo.org/api/records/1/files/study.tar.gz"
    FILES = {
        "study/data.csv": b"site,pH\nA,7.1\nB,6.8\n",
        #: GeoJSON stored under a plain ``.json`` name must still reach the map.
        "study/sites.json": (
            b'{"type": "FeatureCollection", "features": [{"type": "Feature"}]}'
        ),
        "code/plot.py": b"print('tar')\n",
        "docs/notes.md": b"# Notes\n",
        "media/clip.mp4": b"\x00\x00\x00\x18ftypmp42",
        "archives/nested.tar.gz": b"\x1f\x8b\x08\x00fake gzip bytes",
        "scan/field.tif": b"II*\x00",
    }

    def setUp(self) -> None:
        self.payload = _tar_bytes(self.FILES)

    def test_directory_listing_reuses_the_zip_payload(self) -> None:
        with _local_archive(self.payload):
            payload = build_preview(self.TAR_URL, "study.tar.gz")
        self.assertEqual(payload["kind"], "zip")
        self.assertEqual(payload["archive_format"], "tar.gz")
        self.assertEqual(payload["entry_count"], len(self.FILES))
        by_name = {entry["name"]: entry for entry in payload["entries"]}
        self.assertIn("study/data.csv", by_name)
        self.assertEqual(by_name["code/plot.py"]["ext"], ".py")
        self.assertTrue(by_name["code/plot.py"]["size_human"])
        self.assertTrue(by_name["code/plot.py"]["previewable"])
        self.assertFalse(by_name["archives/nested.tar.gz"]["previewable"])

    def test_csv_member_is_parsed_as_table(self) -> None:
        with _local_archive(self.payload):
            payload = build_preview(
                self.TAR_URL, "study.tar.gz", inner="study/data.csv"
            )
        self.assertEqual(payload["kind"], "table")
        self.assertEqual(payload["columns"], ["site", "pH"])
        self.assertEqual(payload["rows"], [["A", "7.1"], ["B", "6.8"]])
        self.assertEqual(payload["inner_path"], "study/data.csv")

    def test_json_member_with_a_feature_collection_renders_a_map(self) -> None:
        with _local_archive(self.payload):
            payload = build_preview(
                self.TAR_URL, "study.tar.gz", inner="study/sites.json"
            )
        self.assertEqual(payload["kind"], "geojson")
        self.assertEqual(payload["geojson"]["type"], "FeatureCollection")
        self.assertEqual(payload["inner_path"], "study/sites.json")

    def test_text_member_is_rendered(self) -> None:
        with _local_archive(self.payload):
            payload = build_preview(
                self.TAR_URL, "study.tar.gz", inner="code/plot.py"
            )
        self.assertEqual(payload["kind"], "text")
        self.assertIn("print('tar')", payload["content"])

    def test_missing_member_is_404(self) -> None:
        with _local_archive(self.payload):
            with self.assertRaises(PreviewError) as ctx:
                build_preview(self.TAR_URL, "study.tar.gz", inner="study/missing.csv")
        self.assertEqual(ctx.exception.status, 404)

    def test_path_traversal_is_rejected(self) -> None:
        for inner in ("../secret.csv", "/etc/passwd", "study/../../secret.csv"):
            with self.subTest(inner=inner), mock.patch.object(
                preview, "_fetch_bytes"
            ) as fetch:
                with self.assertRaises(PreviewError) as ctx:
                    build_preview(self.TAR_URL, "study.tar.gz", inner=inner)
                fetch.assert_not_called()
            self.assertEqual(ctx.exception.status, 400)

    def test_nested_archive_member_is_never_opened(self) -> None:
        with mock.patch.object(preview, "_fetch_bytes") as fetch:
            payload = build_preview(
                self.TAR_URL, "study.tar.gz", inner="archives/nested.tar.gz"
            )
            fetch.assert_not_called()
        self.assertEqual(payload["kind"], "unsupported")
        self.assertEqual(payload["reason"], ARCHIVE_UNSUPPORTED_REASON)

    def test_video_member_explains_the_direct_url_requirement(self) -> None:
        with mock.patch.object(preview, "_fetch_bytes") as fetch:
            payload = build_preview(
                self.TAR_URL, "study.tar.gz", inner="media/clip.mp4"
            )
            fetch.assert_not_called()
        self.assertEqual(payload["kind"], "unsupported")
        self.assertIn("streams from the repository host", payload["reason"])

    def test_oversized_archive_reads_only_a_prefix(self) -> None:
        """A multi-GB TAR is sampled from its first megabyte, never downloaded."""
        oversized = MAX_TAR_BYTES * 3
        fetch = mock.Mock(return_value=(self.payload, True))
        with mock.patch.multiple(
            preview,
            _remote_file_size=mock.Mock(return_value=oversized),
            _fetch_bytes=fetch,
        ):
            payload = build_preview(self.TAR_URL, "study.tar.gz")
        fetch.assert_called_once_with(self.TAR_URL, preview.TAR_PARTIAL_PREFIX_BYTES)
        self.assertEqual(payload["kind"], "zip")
        self.assertTrue(payload["partial_listing"])
        self.assertEqual(payload["archive_bytes"], oversized)
        self.assertEqual(payload["prefix_bytes"], len(self.payload))
        self.assertEqual(payload["archive_format"], "tar.gz")
        self.assertEqual(
            sorted(entry["name"] for entry in payload["entries"]),
            sorted(self.FILES),
        )
        # A prefix cannot be extracted from, so no member is offered.
        for entry in payload["entries"]:
            self.assertFalse(entry["previewable"])

    def test_oversized_archive_without_a_readable_prefix_reports_the_limit(self) -> None:
        oversized = MAX_TAR_BYTES * 3
        with mock.patch.multiple(
            preview,
            _remote_file_size=mock.Mock(return_value=oversized),
            _fetch_bytes=mock.Mock(return_value=(b"not a tar at all" * 100, True)),
        ):
            payload = build_preview(self.TAR_URL, "study.tar.gz")
        self.assertEqual(payload["kind"], "unsupported")
        self.assertIn("25 MB", payload["reason"])
        self.assertEqual(payload["archive_bytes"], oversized)

    def test_truncated_download_is_listed_partially(self) -> None:
        """A cut 25 MB stream keeps the members it recovered, without a re-fetch."""
        fetch = mock.Mock(return_value=(self.payload, True))
        with mock.patch.multiple(
            preview,
            _remote_file_size=mock.Mock(return_value=None),
            _fetch_bytes=fetch,
        ):
            payload = build_preview(self.TAR_URL, "study.tar.gz")
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(payload["kind"], "zip")
        self.assertTrue(payload["partial_listing"])
        self.assertEqual(payload["archive_bytes"], MAX_TAR_BYTES)
        self.assertEqual(
            sorted(entry["name"] for entry in payload["entries"]),
            sorted(self.FILES),
        )

    def test_damaged_archive_reports_a_reason(self) -> None:
        with _local_archive(b"not a tar at all"):
            payload = build_preview(self.TAR_URL, "study.tar.gz")
        self.assertEqual(payload["kind"], "unsupported")
        self.assertIn("TAR", payload["reason"])


class TiffPreviewTests(unittest.TestCase):
    """Pure-Python TIFF decoding: header card plus a PNG data URI."""

    TIFF_URL = "https://zenodo.org/api/records/1/files/scan.tif"

    def test_8bit_rgb_uncompressed_becomes_a_png(self) -> None:
        pixels = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 0])
        payload = _parse_tiff_bytes(_tiff_bytes(pixels, 2, 2))
        self.assertEqual(payload["kind"], "tiff")
        metadata = payload["metadata"]
        self.assertEqual((metadata["width"], metadata["height"]), (2, 2))
        self.assertEqual(metadata["bit_depth"], 8)
        self.assertEqual(metadata["channels"], 3)
        self.assertEqual(metadata["compression"], "uncompressed")
        self.assertFalse(metadata["geotiff"])
        width, height, colour_type, rows = _png_raster(payload)
        self.assertEqual((width, height, colour_type), (2, 2, 2))
        self.assertEqual(rows[0], bytes([255, 0, 0, 0, 255, 0]))
        self.assertEqual(rows[1], bytes([0, 0, 255, 255, 255, 0]))

    def test_16bit_grayscale_deflate_is_normalised(self) -> None:
        values = struct.pack("<6H", 1000, 1000, 5000, 5000, 3000, 3000)
        raw = _tiff_bytes(values, 3, 2, bits=(16,), compression=8, photometric=1)
        payload = _parse_tiff_bytes(raw)
        self.assertEqual(payload["metadata"]["bit_depth"], 16)
        self.assertEqual(payload["metadata"]["compression"], "Deflate")
        self.assertIn("normalised", payload["note"])
        width, height, colour_type, rows = _png_raster(payload)
        self.assertEqual((width, height, colour_type), (3, 2, 0))
        self.assertEqual(list(rows[0]), [0, 0, 255])
        self.assertEqual(list(rows[1]), [255, 128, 128])

    def test_packbits_strip_is_decoded(self) -> None:
        pixels = bytes([10, 20, 30, 40, 50, 60])
        raw = _tiff_bytes(pixels, 3, 2, bits=(8,), compression=32773, photometric=1)
        payload = _parse_tiff_bytes(raw)
        self.assertEqual(payload["metadata"]["compression"], "PackBits")
        _width, _height, _type, rows = _png_raster(payload)
        self.assertEqual(list(rows[0]), [10, 20, 30])

    def test_white_is_zero_is_inverted(self) -> None:
        raw = _tiff_bytes(bytes([0, 255]), 2, 1, bits=(8,), photometric=0)
        payload = _parse_tiff_bytes(raw)
        self.assertIn("inverted", payload["note"])
        _width, _height, _type, rows = _png_raster(payload)
        self.assertEqual(list(rows[0]), [255, 0])

    def test_geotiff_tags_reach_the_metadata_card(self) -> None:
        geo_keys = (1, 1, 0, 4, 3072, 0, 1, 2056)
        raw = _tiff_bytes(
            bytes([1, 2, 3, 4]),
            2,
            2,
            bits=(8,),
            photometric=1,
            extra_tags=(
                (33550, 12, [25.0, 25.0, 0.0]),
                (33922, 12, [0.0, 0.0, 0.0, 2600000.0, 1200000.0, 0.0]),
                (34735, 3, list(geo_keys)),
            ),
        )
        metadata = _parse_tiff_bytes(raw)["metadata"]
        self.assertTrue(metadata["geotiff"])
        self.assertEqual(metadata["epsg"], 2056)
        self.assertEqual(metadata["pixel_scale"], [25.0, 25.0, 0.0])
        self.assertEqual(metadata["tiepoint"][3:5], [2600000.0, 1200000.0])


    def test_unsupported_compression_keeps_the_header_card(self) -> None:
        """LZW cannot be expanded with ``zlib``: the metadata must still show."""
        raw = _tiff_bytes(bytes([1, 2, 3, 4]), 2, 2, bits=(8,), compression=5)
        payload = _parse_tiff_bytes(raw)
        self.assertEqual(payload["kind"], "tiff")
        self.assertNotIn("image_url", payload)
        self.assertEqual(payload["metadata"]["compression"], "LZW")
        self.assertIn("LZW compression", payload["reason"])
        self.assertIn("download the original", payload["reason"])

    def test_palette_photometric_keeps_the_header_card(self) -> None:
        """Indexed colours need a palette lookup, not an intensity stretch."""
        raw = _tiff_bytes(bytes([0, 1, 2, 3]), 2, 2, bits=(8,), photometric=3)
        payload = _parse_tiff_bytes(raw)
        self.assertNotIn("image_url", payload)
        self.assertEqual(payload["metadata"]["photometric"], "Palette")
        self.assertIn("colour-mapping", payload["reason"])

    def test_direct_tiff_is_decoded_through_the_shared_fetcher(self) -> None:
        raw = _tiff_bytes(bytes([9, 9, 9, 9]), 2, 2, bits=(8,), photometric=1)
        fetch = mock.Mock(return_value=(raw, False))
        with mock.patch.multiple(
            preview,
            _remote_file_size=mock.Mock(return_value=None),
            _fetch_bytes=fetch,
        ):
            payload = build_preview(self.TIFF_URL, "scan.tif")
        self.assertEqual(payload["kind"], "tiff")
        self.assertTrue(payload["image_url"].startswith("data:image/png;base64,"))
        fetch.assert_called_once_with(self.TIFF_URL, preview.MAX_TIFF_INLINE_BYTES)

    def test_oversized_tiff_reads_only_its_header(self) -> None:
        raw = _tiff_bytes(bytes([1, 2, 3, 4]), 2, 2, bits=(8,), photometric=1)
        huge = preview.MAX_TIFF_INLINE_BYTES * 8
        fetch = mock.Mock(return_value=(raw, True))
        with mock.patch.multiple(
            preview,
            _remote_file_size=mock.Mock(return_value=huge),
            _fetch_bytes=fetch,
        ):
            payload = build_preview(self.TIFF_URL, "scan.tif")
        fetch.assert_called_once_with(self.TIFF_URL, TIFF_HEADER_PREFIX_BYTES)
        self.assertEqual(payload["kind"], "tiff")
        self.assertEqual(payload["metadata"]["width"], 2)
        self.assertEqual(payload["file_bytes"], huge)

    def test_non_tiff_bytes_report_the_header_error(self) -> None:
        payload = _parse_tiff_bytes(b"II*\x00" + b"\xff" * 4)
        self.assertEqual(payload["kind"], "unsupported")
        self.assertIn("TIFF", payload["reason"])

    def test_tiff_member_inside_a_zip_is_decoded(self) -> None:
        files = {
            "rasters/field.tif": _tiff_bytes(
                bytes([5, 5, 5, 5]), 2, 2, bits=(8,), photometric=1
            )
        }
        with _local_zip(_zip_bytes(files)):
            payload = build_preview(
                ZIP_URL, "FigureData.zip", inner="rasters/field.tif"
            )
        self.assertEqual(payload["kind"], "tiff")
        self.assertEqual(payload["metadata"]["width"], 2)
        self.assertEqual(payload["inner_path"], "rasters/field.tif")


class MediaPreviewTests(unittest.TestCase):
    """Video is hot-linked, GIF joins the image family, no payload is fetched."""

    def test_video_is_hot_linked_without_a_backend_fetch(self) -> None:
        url = "https://zenodo.org/api/records/1/files/drone.mp4"
        with mock.patch.object(preview, "_fetch_bytes") as fetch:
            payload = build_preview(url, "drone.mp4")
            fetch.assert_not_called()
        self.assertEqual(
            payload,
            {"kind": "video", "video_url": url, "mime": "video/mp4"},
        )

    def test_webm_and_mov_carry_their_mime_type(self) -> None:
        cases = {
            "clip.webm": "video/webm",
            "clip.mov": "video/quicktime",
        }
        for name, mime in cases.items():
            url = f"https://zenodo.org/api/records/1/files/{name}"
            with self.subTest(name=name), mock.patch.object(
                preview, "_fetch_bytes"
            ) as fetch:
                payload = build_preview(url, name)
                fetch.assert_not_called()
            self.assertEqual(payload["kind"], "video")
            self.assertEqual(payload["mime"], mime)

    def test_gif_is_hot_linked_like_other_images(self) -> None:
        url = "https://zenodo.org/api/records/1/files/timeline.gif"
        payload = build_preview(url, "timeline.gif")
        self.assertEqual(payload, {"kind": "image", "image_url": url})

    def test_gif_member_inside_a_zip_becomes_a_data_uri(self) -> None:
        raw = b"GIF89a" + b"\x00" * 8
        with _local_zip(_zip_bytes({"anim/timeline.gif": raw})):
            payload = build_preview(
                ZIP_URL, "FigureData.zip", inner="anim/timeline.gif"
            )
        self.assertEqual(payload["kind"], "image")
        self.assertTrue(payload["image_url"].startswith("data:image/gif;base64,"))
        self.assertTrue(payload["from_zip"])


class GeojsonMapTests(unittest.TestCase):
    """Projected-CRS reprojection and FeatureCollection sampling."""

    @staticmethod
    def _crs_point(crs_name, x, y):
        """One-point FeatureCollection that declares a CRS by name or code."""
        return json.dumps(
            {
                "type": "FeatureCollection",
                "crs": {"type": "name", "properties": {"name": crs_name}},
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [x, y]},
                        "properties": {},
                    }
                ],
            }
        ).encode("utf-8")

    @staticmethod
    def _point(x, y):
        return json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [x, y]},
                        "properties": {"name": "Bern"},
                    }
                ],
            }
        ).encode("utf-8")

    def test_lv95_is_transformed_to_wgs84(self) -> None:
        payload = _parse_structured_bytes(
            self._point(2600000, 1200000), False, ".geojson"
        )
        coordinates = payload["geojson"]["features"][0]["geometry"]["coordinates"]
        self.assertAlmostEqual(coordinates[0], 7.4386, places=3)
        self.assertAlmostEqual(coordinates[1], 46.9511, places=3)
        self.assertEqual(payload["reprojected_from"], ["EPSG:2056"])

    def test_lv03_is_transformed_to_wgs84(self) -> None:
        payload = _parse_structured_bytes(
            self._point(600000, 200000), False, ".geojson"
        )
        coordinates = payload["geojson"]["features"][0]["geometry"]["coordinates"]
        self.assertAlmostEqual(coordinates[0], 7.4386, places=3)
        self.assertAlmostEqual(coordinates[1], 46.9511, places=3)
        self.assertEqual(payload["reprojected_from"], ["EPSG:21781"])

    def test_a_json_body_with_swiss_metres_is_reprojected_too(self) -> None:
        payload = _parse_structured_bytes(
            self._point(2600000, 1200000), False, ".json"
        )
        self.assertEqual(payload["kind"], "geojson")
        self.assertEqual(payload["reprojected_from"], ["EPSG:2056"])

    def test_wgs84_coordinates_are_left_untouched(self) -> None:
        payload = _parse_structured_bytes(
            self._point(7.4386, 46.9511), False, ".geojson"
        )
        coordinates = payload["geojson"]["features"][0]["geometry"]["coordinates"]
        self.assertEqual(coordinates, [7.4386, 46.9511])
        self.assertNotIn("reprojected_from", payload)

    def test_nested_geometries_are_reprojected(self) -> None:
        document = {
            "type": "Feature",
            "geometry": {
                "type": "GeometryCollection",
                "geometries": [
                    {
                        "type": "LineString",
                        "coordinates": [[2600000, 1200000], [2600100, 1200100]],
                    }
                ],
            },
            "properties": {},
        }
        payload = _parse_structured_bytes(
            json.dumps(document).encode("utf-8"), False, ".geojson"
        )
        line = payload["geojson"]["geometry"]["geometries"][0]["coordinates"]
        self.assertAlmostEqual(line[0][0], 7.4386, places=3)
        self.assertGreater(line[1][0], line[0][0])
        self.assertGreater(line[1][1], line[0][1])

    def test_feature_collection_is_sampled_at_the_cap(self) -> None:
        total = preview.MAX_GEOJSON_FEATURES + 100
        features = [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [7.0, 46.0]},
                "properties": {"index": index},
            }
            for index in range(total)
        ]
        payload = _parse_structured_bytes(
            json.dumps({"type": "FeatureCollection", "features": features}).encode(),
            False,
            ".geojson",
        )
        self.assertEqual(payload["kind"], "geojson")
        self.assertEqual(
            len(payload["geojson"]["features"]), preview.MAX_GEOJSON_FEATURES
        )
        self.assertEqual(payload["feature_count"], total)
        self.assertEqual(payload["features_shown"], preview.MAX_GEOJSON_FEATURES)

    def test_oversized_geojson_prefix_is_streamed_into_a_map(self) -> None:
        """A FeatureCollection cut at 2 MB still renders the features it contains."""
        padding = "x" * 1000
        features = [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [7.0, 46.0]},
                "properties": {"index": index, "note": padding},
            }
            for index in range(3000)
        ]
        document = (
            '{"type": "FeatureCollection", "features": ['
            + ",".join(json.dumps(feature) for feature in features)
            + "]}"
        ).encode("utf-8")
        self.assertGreater(len(document), MAX_GEOJSON_BYTES)

        payload = _parse_structured_bytes(
            document[:MAX_GEOJSON_BYTES], True, ".geojson"
        )
        self.assertEqual(payload["kind"], "geojson")
        self.assertNotIn("content", payload)
        self.assertTrue(payload["truncated_preview"])
        self.assertEqual(payload["byte_limit"], MAX_GEOJSON_BYTES)
        self.assertEqual(payload["features_shown"], MAX_GEOJSON_FEATURES)
        self.assertEqual(len(payload["geojson"]["features"]), MAX_GEOJSON_FEATURES)
        self.assertEqual(payload["geojson"]["features"][0]["properties"]["index"], 0)
        self.assertEqual(
            payload["geojson"]["features"][-1]["properties"]["index"],
            MAX_GEOJSON_FEATURES - 1,
        )

    def test_geojson_caps_stay_inside_the_browser_budget(self) -> None:
        """2 MB and 1 500 features: the map payload the overlay can draw fast."""
        self.assertEqual(MAX_GEOJSON_BYTES, 2 * 1024 * 1024)
        self.assertEqual(MAX_GEOJSON_FEATURES, 1500)

    def test_truncated_geojson_reaches_the_map_through_build_preview(self) -> None:
        prefix = (
            b'{"type": "FeatureCollection", "features": ['
            b'{"type": "Feature", "geometry": null, "properties": {"id": 1}},'
            b'{"type": "Feature", "geometry": null, "properties": {"id": 2}},'
            b'{"type": "Feature", "geom'
        )
        url = "https://zenodo.org/api/records/1/files/huge.geojson"
        with mock.patch.object(preview, "_fetch_bytes", return_value=(prefix, True)):
            payload = build_preview(url, "huge.geojson")
        self.assertEqual(payload["kind"], "geojson")
        self.assertTrue(payload["truncated_preview"])
        self.assertEqual(payload["features_shown"], 2)
        self.assertEqual(
            [feature["properties"]["id"] for feature in payload["geojson"]["features"]],
            [1, 2],
        )

    def test_truncated_json_that_is_not_a_collection_stays_text(self) -> None:
        prefix = b'{"type": "dataset", "features": [{"id": 1}, {"id": 2},'
        payload = _parse_structured_bytes(prefix, True, ".json")
        self.assertEqual(payload["kind"], "text")
        self.assertTrue(payload["truncated"])

    def test_a_small_feature_collection_is_never_sampled(self) -> None:
        payload = _parse_structured_bytes(
            b'{"type": "FeatureCollection", "features": [{"type": "Feature"}]}',
            False,
            ".geojson",
        )
        self.assertNotIn("features_shown", payload)
        self.assertNotIn("feature_count", payload)

    def test_declared_british_grid_crs_is_not_mistaken_for_swiss_lv03(self) -> None:
        """``[532949, 179188]`` hits the LV03 ranges but is British National Grid.

        It must land in London, not in Bern/Thun where the Swiss formulas would
        put it (~6.5 E / 46.7 N).
        """
        document = {
            "type": "FeatureCollection",
            "crs": {
                "type": "name",
                "properties": {"name": "urn:ogc:def:crs:EPSG::27700"},
            },
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [532949, 179188]},
                    "properties": {"name": "London"},
                }
            ],
        }
        payload = _parse_structured_bytes(
            json.dumps(document).encode("utf-8"), False, ".geojson"
        )
        self.assertEqual(payload["kind"], "geojson")
        coordinates = payload["geojson"]["features"][0]["geometry"]["coordinates"]
        self.assertAlmostEqual(coordinates[0], -0.086, places=2)
        self.assertAlmostEqual(coordinates[1], 51.497, places=2)
        self.assertEqual(payload["reprojected_from"], ["EPSG:27700"])
        self.assertNotIn("unsupported_crs", payload)

    def test_declared_osgb36_crs_transforms_to_london(self) -> None:
        """Trafalgar Square ``[530034, 180381]`` -> ``lon -0.128, lat 51.508``."""
        payload = _parse_structured_bytes(
            self._crs_point(
                "urn:ogc:def:crs:EPSG::27700", 530034, 180381
            ),
            False,
            ".geojson",
        )
        self.assertEqual(payload["kind"], "geojson")
        coordinates = payload["geojson"]["features"][0]["geometry"]["coordinates"]
        self.assertAlmostEqual(coordinates[0], -0.128, places=2)
        self.assertAlmostEqual(coordinates[1], 51.508, places=2)
        self.assertEqual(payload["reprojected_from"], ["EPSG:27700"])
        self.assertNotIn("unsupported_crs", payload)

    def test_declared_web_mercator_crs_transforms_to_wgs84(self) -> None:
        """``EPSG:3857`` metres -> ``lon = x / R``, ``lat = 2 atan(e^(y/R)) - pi/2``."""
        payload = _parse_structured_bytes(
            self._crs_point("urn:ogc:def:crs:EPSG::3857", 830000, 5900000),
            False,
            ".geojson",
        )
        self.assertEqual(payload["kind"], "geojson")
        coordinates = payload["geojson"]["features"][0]["geometry"]["coordinates"]
        self.assertAlmostEqual(coordinates[0], 7.456, places=3)
        self.assertAlmostEqual(coordinates[1], 46.742, places=3)
        self.assertEqual(payload["reprojected_from"], ["EPSG:3857"])
        self.assertNotIn("unsupported_crs", payload)

    def test_unknown_projected_crs_is_still_left_untouched(self) -> None:
        """UTM 32N (``EPSG:32632``) has no built-in inverse: list, never map."""
        payload = _parse_structured_bytes(
            self._crs_point("urn:ogc:def:crs:EPSG::32632", 500000, 5800000),
            False,
            ".geojson",
        )
        self.assertEqual(payload["kind"], "geojson")
        coordinates = payload["geojson"]["features"][0]["geometry"]["coordinates"]
        self.assertEqual(coordinates, [500000, 5800000])
        self.assertNotIn("reprojected_from", payload)
        self.assertIn("32632", payload["unsupported_crs"])

    def test_declared_swiss_crs_still_transforms(self) -> None:
        for crs_name in ("urn:ogc:def:crs:EPSG::2056", "CH1903+ / LV95"):
            document = {
                "type": "FeatureCollection",
                "crs": {"type": "name", "properties": {"name": crs_name}},
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {
                            "type": "Point",
                            "coordinates": [2600000, 1200000],
                        },
                        "properties": {},
                    }
                ],
            }
            with self.subTest(crs=crs_name):
                payload = _parse_structured_bytes(
                    json.dumps(document).encode("utf-8"), False, ".geojson"
                )
                coordinates = payload["geojson"]["features"][0]["geometry"][
                    "coordinates"
                ]
                self.assertAlmostEqual(coordinates[0], 7.4386, places=3)
                self.assertEqual(payload["reprojected_from"], ["EPSG:2056"])
                self.assertNotIn("unsupported_crs", payload)

    def test_declared_wgs84_crs_is_neither_transformed_nor_flagged(self) -> None:
        document = {
            "type": "FeatureCollection",
            "crs": {
                "type": "name",
                "properties": {"name": "urn:ogc:def:crs:OGC:1.3:CRS84"},
            },
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [7.4386, 46.9511]},
                    "properties": {},
                }
            ],
        }
        payload = _parse_structured_bytes(
            json.dumps(document).encode("utf-8"), False, ".geojson"
        )
        coordinates = payload["geojson"]["features"][0]["geometry"]["coordinates"]
        self.assertEqual(coordinates, [7.4386, 46.9511])
        self.assertNotIn("reprojected_from", payload)
        self.assertNotIn("unsupported_crs", payload)

    def test_truncated_preview_keeps_the_declared_foreign_crs_warning(self) -> None:
        prefix = (
            b'{"type": "FeatureCollection", "crs": {"type": "name", "properties": '
            b'{"name": "urn:ogc:def:crs:EPSG::32632"}}, "features": ['
            b'{"type": "Feature", "geometry": {"type": "Point", "coordinates": '
            b'[500000, 5800000]}, "properties": {}}, {"type": "Feature", "geo'
        )
        payload = _parse_structured_bytes(prefix, True, ".geojson")
        self.assertEqual(payload["kind"], "geojson")
        self.assertTrue(payload["truncated_preview"])
        self.assertEqual(payload["features_shown"], 1)
        coordinates = payload["geojson"]["features"][0]["geometry"]["coordinates"]
        self.assertEqual(coordinates, [500000, 5800000])
        self.assertNotIn("reprojected_from", payload)
        self.assertIn("32632", payload["unsupported_crs"])

    def test_truncated_osgb36_prefix_is_recovered_and_reprojected(self) -> None:
        prefix = (
            b'{"type": "FeatureCollection", "crs": {"type": "name", "properties": '
            b'{"name": "urn:ogc:def:crs:EPSG::27700"}}, "features": ['
            b'{"type": "Feature", "geometry": {"type": "Point", "coordinates": '
            b'[532949, 179188]}, "properties": {}}, {"type": "Feature", "geo'
        )
        payload = _parse_structured_bytes(prefix, True, ".geojson")
        self.assertEqual(payload["kind"], "geojson")
        self.assertTrue(payload["truncated_preview"])
        self.assertEqual(payload["features_shown"], 1)
        self.assertEqual(payload["reprojected_from"], ["EPSG:27700"])
        self.assertNotIn("unsupported_crs", payload)
        coordinates = payload["geojson"]["features"][0]["geometry"]["coordinates"]
        self.assertAlmostEqual(coordinates[0], -0.086, places=2)
        self.assertAlmostEqual(coordinates[1], 51.497, places=2)


class PreviewStructureGuardTests(unittest.TestCase):
    """3Dmol is pinned, and the WebGL guards are exercised offline in node."""

    PREVIEW_JS = config.BASE_DIR / "frontend" / "preview.js"
    HARNESS = config.BASE_DIR / "tests" / "preview_structure_harness.js"

    def test_3dmol_cdn_url_stays_pinned_to_a_release(self) -> None:
        """An unpinned ``3dmol/build/...`` path would swap the renderer silently."""
        source = self.PREVIEW_JS.read_text(encoding="utf-8")
        match = re.search(r'PREVIEW_3DMOL_URL\s*=\s*"([^"]+)"', source)
        self.assertIsNotNone(match, "PREVIEW_3DMOL_URL must stay a plain literal")
        url = match.group(1)
        self.assertRegex(
            url,
            r"^https://cdn\.jsdelivr\.net/npm/3dmol@\d+\.\d+\.\d+/build/3Dmol-min\.js$",
        )

    def test_leaflet_cdn_urls_stay_pinned_too(self) -> None:
        """The map tab loads Leaflet from unpkg: the version must be explicit."""
        source = self.PREVIEW_JS.read_text(encoding="utf-8")
        self.assertIn("https://unpkg.com/leaflet@1.9.4/dist/leaflet.js", source)
        self.assertIn("https://unpkg.com/leaflet@1.9.4/dist/leaflet.css", source)

    def test_webgl_guard_harness_passes(self) -> None:
        """Run the structure guards (parsers, WebGL probe, 2D fallback, teardown)."""
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; the WebGL guard harness cannot run")
        result = subprocess.run(
            [node, str(self.HARNESS)],
            cwd=config.BASE_DIR,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("preview structure guards: ok", result.stdout)


if __name__ == "__main__":
    unittest.main()


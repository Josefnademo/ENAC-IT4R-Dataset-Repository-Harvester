"""Bounded, read-only preview of remote record files.

The dashboard lets a researcher glance at a CSV, a PDF, source code or the table
of contents of a multi-gigabyte ZIP without downloading the record. This module
therefore never reads more than a hard byte budget per format, and inspects
remote ZIP archives through HTTP ``Range`` requests so that only the central
directory travels over the wire. TAR archives have no directory, so they are
streamed once under a 25 MB budget instead; a larger one is sampled from its
first megabyte so the leading member headers still reach the listing. A file
stored inside either archive can be previewed on its own (``inner`` argument):
only that member is read.

``PREVIEW_REGISTRY`` is the single declarative table mapping every previewable
extension (or exact basename such as ``Makefile``) to a handler kind and its
byte budget, and direct URLs and archive members both render through the same
byte parsers. Spreadsheets (``.xlsx``) and Jupyter notebooks (``.ipynb``) are
parsed with the standard library only — ``zipfile`` plus ``xml.etree`` for the
former, ``json`` for the latter — so a tabular file always reaches the same
Table/Profile/Chart views whatever its container. TIFF rasters are decoded with
``struct`` + ``zlib`` into a PNG data URI, videos are hot-linked to the native
``<video>`` element, and nothing ever leaves the standard library.

Security: only ``https://`` URLs on ``zenodo.org`` or ``infoscience.epfl.ch``
are accepted (SSRF allow-list), and every fetch is bounded.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import logging
import lzma
import math
import re
import struct
import tarfile
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import REQUEST_HEADERS
from .models import build_file_summary, file_extension, human_size

logger = logging.getLogger("enac_it4r.harvester")

#: Hosts the preview endpoint may read from (SSRF allow-list).
ALLOWED_HOSTS = ("zenodo.org", "infoscience.epfl.ch")

TABULAR_BYTE_LIMIT = 262144      # 256 KB
STRUCTURED_BYTE_LIMIT = 1048576  # 1 MB
TEXT_BYTE_LIMIT = 262144         # 256 KB
#: GeoJSON is drawn on a Leaflet map, so the map itself — not a text pane — is
#: what the budget protects: 2 MB keeps the parse fast and Leaflet responsive on
#: large survey exports while the feature list is sampled separately
#: (:data:`MAX_GEOJSON_FEATURES`).
MAX_GEOJSON_BYTES = 2 * 1024 * 1024
#: A FeatureCollection keeps this many features on the map; the rest is reported
#: by a banner instead of falling back to raw JSON.
MAX_GEOJSON_FEATURES = 1500
MAX_TABLE_ROWS = 100
MAX_ZIP_ENTRIES = 200

#: Uncompressed ceiling for one ZIP member read into memory (10 MB).
MAX_ZIP_MEMBER_BYTES = 10485760
#: An image extracted from a ZIP is base64-inlined; keep the payload small.
MAX_INNER_IMAGE_BYTES = 4194304
#: A PDF extracted from a ZIP is base64-inlined too.
MAX_INNER_PDF_BYTES = 8 * 1024 * 1024
#: A spreadsheet is unzipped and parsed in memory: cap it well below the ZIP
#: member ceiling so one Excel sheet cannot stall the request handler.
MAX_INNER_XLSX_BYTES = 4 * 1024 * 1024
#: A TAR archive has no central directory, so the whole (compressed) archive is
#: streamed once and read in memory: 25 MB is the hard inspection budget.
MAX_TAR_BYTES = 25 * 1024 * 1024
#: A TAR above that budget is sampled from its first megabyte only: the leading
#: member headers travel there, which is enough for a partial listing.
TAR_PARTIAL_PREFIX_BYTES = 1024 * 1024
#: A TIFF raster is decoded in pure Python: only files within this budget are
#: expanded, larger ones report their header card instead.
MAX_TIFF_INLINE_BYTES = 12 * 1024 * 1024
#: Prefix read when a TIFF is larger than the inline budget: enough for the
#: header, the IFD chain and a typical GeoTIFF key directory.
TIFF_HEADER_PREFIX_BYTES = 1024 * 1024
#: Decoding allocates the whole raster: 16 M samples is ~48 MB as RGB.
MAX_TIFF_PIXELS = 16_000_000

IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}

#: Video never travels through the backend: the browser streams it from the
#: repository host, so no byte budget applies.
VIDEO_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
}

#: Source code, configuration and documentation all share the text viewer.
_TEXT_EXTENSIONS = (
    ".txt", ".md", ".rst", ".tex", ".bib",
    ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".xml",
    ".py", ".sh", ".bash", ".zsh", ".js", ".ts", ".jsx", ".tsx", ".vue",
    ".c", ".cpp", ".h", ".hpp", ".rs", ".go", ".java",
    ".r", ".jl", ".m", ".sql",
    ".cff", ".rmd", ".cs", ".groovy", ".tcl", ".ijm",
    ".sha256", ".in", ".errors",
    ".gitignore", ".env.example",
)

#: Single source of truth for previewable formats: normalized extension (or
#: exact lower-case basename) -> ``(handler_kind, byte_limit)``.
PREVIEW_REGISTRY: Dict[str, Tuple[str, int]] = {
    ".csv": ("table", TABULAR_BYTE_LIMIT),
    ".tsv": ("table", TABULAR_BYTE_LIMIT),
    ".xlsx": ("xlsx", MAX_INNER_XLSX_BYTES),
    ".json": ("structured", MAX_GEOJSON_BYTES),
    ".geojson": ("structured", MAX_GEOJSON_BYTES),
    ".ipynb": ("notebook", STRUCTURED_BYTE_LIMIT),
    ".zip": ("zip", 0),
    # TAR archives are read whole (no central directory), so the listing and its
    # members share the same 25 MB fetch budget.
    ".tar": ("tar", 0),
    ".tar.gz": ("tar", 0),
    ".tgz": ("tar", 0),
    ".tar.bz2": ("tar", 0),
    ".tbz2": ("tar", 0),
    ".tar.xz": ("tar", 0),
    ".txz": ("tar", 0),
    ".pdf": ("pdf", MAX_INNER_PDF_BYTES),
    ".tif": ("tiff", MAX_TIFF_INLINE_BYTES),
    ".tiff": ("tiff", MAX_TIFF_INLINE_BYTES),
    # Molecular structures keep the text viewer but get the 1 MB budget: a
    # crystal or protein file cut at 256 KB loses most of its atoms. The
    # overlay draws them in 3D from the same text payload.
    ".xyz": ("text", STRUCTURED_BYTE_LIMIT),
    ".pdb": ("text", STRUCTURED_BYTE_LIMIT),
    ".cif": ("text", STRUCTURED_BYTE_LIMIT),
    # Extensionless files every repository and code archive contains.
    "makefile": ("text", TEXT_BYTE_LIMIT),
    "dockerfile": ("text", TEXT_BYTE_LIMIT),
    "license": ("text", TEXT_BYTE_LIMIT),
    "readme": ("text", TEXT_BYTE_LIMIT),
    **{ext: ("image", MAX_INNER_IMAGE_BYTES) for ext in IMAGE_MIME_TYPES},
    **{ext: ("video", 0) for ext in VIDEO_MIME_TYPES},
    **{ext: ("text", TEXT_BYTE_LIMIT) for ext in _TEXT_EXTENSIONS},
}

#: One Range read coalesces the whole ZIP central directory into a few calls.
#: Reads near the end of the archive are aligned to the last block, so the
#: end-of-central-directory record, the zip64 locator and the central
#: directory usually travel in a single request.
READ_AHEAD_BYTES = 1048576
#: Hard ceiling for an unbounded ``read()``; ``io`` allows any size, zipfile
#: only ever asks for the 22-byte end record that way.
MAX_UNBOUNDED_READ = 1048576
#: ZIP metadata budget: the central directory grows with the entry count, so an
#: archive with millions of members is refused instead of read into memory.
MAX_ZIP_BYTES = 12582912

CHUNK_SIZE = 65536
PROBE_TIMEOUT = 10
#: A slow HEAD is skipped in favour of a one-byte Range probe.
HEAD_TIMEOUT = 6
#: Read budget of one preview request. A preview only ever reads a few hundred
#: kilobytes, so anything above this is an upstream hang: Zenodo's file server
#: answers slow large objects with ``504 Gateway Time-out`` after a long stall,
#: and waiting two minutes would freeze the modal. Failing after 30 s instead
#: surfaces a clean UI message while the visitor can still download the file.
PREVIEW_TIMEOUT = 30
#: Wall-clock budget of one ``_fetch_bytes()`` stream. A trickling CDN can keep
#: the per-read timeout happy for minutes, so the loop itself stops once this
#: many seconds have elapsed and keeps whatever already arrived.
PREVIEW_FETCH_WALL_SECONDS = 20.0

#: Transient failures of a pooled keep-alive socket: the CDN closes it while
#: idle (connect error) or hands out a socket that is already dead.
#: ``raise_on_status=False`` keeps real HTTP errors visible to the callers
#: instead of burning the retry budget on them. ``read=0`` because a read retry
#: silently re-downloads a multi-megabyte stream: a mid-stream failure is
#: salvaged from the bytes already in memory instead (:func:`_fetch_bytes`).
RETRY_POLICY = Retry(
    total=2,
    connect=2,
    read=0,
    backoff_factor=0.25,
    allowed_methods=frozenset(["GET", "HEAD"]),
    raise_on_status=False,
)

#: One pooled session for every preview fetch: successive clicks against the
#: same repository reuse the established TLS connection instead of handshaking.
HTTP_SESSION = requests.Session()
HTTP_SESSION.mount(
    "https://",
    HTTPAdapter(pool_connections=4, pool_maxsize=8, max_retries=RETRY_POLICY),
)

GEOJSON_TYPES = frozenset(
    {
        "FeatureCollection",
        "Feature",
        "GeometryCollection",
        "Point",
        "MultiPoint",
        "LineString",
        "MultiLineString",
        "Polygon",
        "MultiPolygon",
    }
)

UNSUPPORTED_BINARY_REASON = (
    "Binary scientific format — download record to inspect in Python/QGIS"
)
ARCHIVE_UNSUPPORTED_REASON = "Archive format — download to inspect locally"
NO_RANGE_REASON = "Remote server does not support partial ZIP inspection"
BAD_ZIP_REASON = "Cannot read the remote ZIP central directory"
BAD_XLSX_REASON = "Cannot read the spreadsheet container"
BAD_TAR_REASON = "Cannot read the TAR archive (damaged or non-TAR content)"
INNER_VIDEO_REASON = (
    "Video streams from the repository host — download the archive member to play it"
)
#: Archives that cannot be inspected at all. ZIP and TAR are handled above; the
#: remaining formats either need a proprietary decoder or are a single compressed
#: stream with no member list, so the generic "binary scientific format" wording
#: would be misleading for them.
_ARCHIVE_EXTENSIONS = (".zip", ".rar", ".7z", ".bz2", ".xz")


def _unsupported_reason(filename: str) -> str:
    """Honest reason for a file the registry cannot render."""
    text = str(filename or "").casefold()
    if text.endswith(_ARCHIVE_EXTENSIONS):
        return ARCHIVE_UNSUPPORTED_REASON
    return UNSUPPORTED_BINARY_REASON


def resolve_preview_spec(filename: str) -> Tuple[str, int]:
    """Return ``(handler_kind, byte_limit)`` for one filename or member path.

    Exact base names win over extensions, so ``Makefile``, ``LICENSE`` or
    ``README`` are recognised without one, while ``README.md`` still resolves
    through ``.md``. Unknown formats answer ``("unsupported", 0)``.
    """
    text = str(filename or "").strip().replace("\\", "/")
    if not text:
        return ("unsupported", 0)
    basename = text.rsplit("/", 1)[-1].casefold()
    spec = PREVIEW_REGISTRY.get(basename)
    if spec is not None:
        return spec
    return PREVIEW_REGISTRY.get(file_extension(basename), ("unsupported", 0))


def supported_preview_extensions() -> List[str]:
    """Every registry key, so the UI never hardcodes the previewable formats."""
    return sorted(PREVIEW_REGISTRY)


class PreviewError(Exception):
    """A preview request that must be answered with an HTTP error."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def validate_preview_url(url: Any) -> str:
    """Return the URL when it is an allowed HTTPS target, else raise 400."""
    text = str(url or "").strip()
    if not text:
        raise PreviewError("missing 'url' parameter")
    try:
        parts = urlsplit(text)
    except ValueError:
        raise PreviewError("invalid 'url' parameter") from None
    if parts.scheme.casefold() != "https":
        raise PreviewError("only https:// URLs can be previewed")
    if "@" in parts.netloc:
        raise PreviewError("credential-bearing URLs are not allowed")
    host = (parts.hostname or "").casefold()
    if host not in ALLOWED_HOSTS:
        raise PreviewError(
            "host not allowed: only zenodo.org and infoscience.epfl.ch "
            "can be previewed"
        )
    return text


# ---------------------------------------------------------------------------
# On-demand file inventory
# ---------------------------------------------------------------------------
#: ``source_id`` of a Zenodo record ("zenodo-1234567") and the DOI form
#: ("10.5281/zenodo.1234567") of the same record.
ZENODO_SOURCE_ID_RE = re.compile(r"^zenodo-(\d+)$", re.IGNORECASE)
ZENODO_DOI_RE = re.compile(r"^10\.5281/zenodo\.(\d+)$", re.IGNORECASE)
ZENODO_RECORD_URL = "https://zenodo.org/api/records/{recid}"


def resolve_zenodo_record_id(record: Dict[str, Any]) -> str:
    """Return the numeric Zenodo record ID carried by a harvested record."""
    record = record or {}
    match = ZENODO_SOURCE_ID_RE.match(str(record.get("source_id") or "").strip())
    if match:
        return match.group(1)
    match = ZENODO_DOI_RE.match(str(record.get("doi") or "").strip())
    return match.group(1) if match else ""


def fetch_record_file_summary(record: Dict[str, Any]) -> Dict[str, Any]:
    """Rebuild the file inventory of a record stored without preview entries.

    Rows harvested before the preview feature (or outside the current window)
    only know the file count. One lightweight call to the Zenodo record endpoint
    returns the same ``file_summary`` the scraper would have produced, and the
    caller caches it back into SQLite.
    """
    record = record or {}
    existing = record.get("file_summary") or {}
    if isinstance(existing, dict) and existing.get("entries"):
        return existing

    recid = resolve_zenodo_record_id(record)
    if not recid:
        raise PreviewError(
            "This repository does not expose downloadable file metadata for "
            "this record.",
            404,
        )

    url = ZENODO_RECORD_URL.format(recid=recid)
    try:
        response = _session_get(
            url,
            headers=dict(REQUEST_HEADERS),
            timeout=(PROBE_TIMEOUT, PREVIEW_TIMEOUT),
        )
        if response.status_code >= 400:
            raise PreviewError(
                f"Zenodo cannot refresh the file list (HTTP {response.status_code}).",
                502,
            )
        payload = response.json()
    except PreviewError:
        raise
    except (requests.RequestException, ValueError) as exc:
        raise PreviewError(
            f"Cannot reach Zenodo to refresh the file list: {exc}", 502
        ) from exc

    if not isinstance(payload, dict):
        raise PreviewError("Zenodo returned an unexpected record payload.", 502)
    return build_file_summary(payload.get("files"), recid)


# ---------------------------------------------------------------------------
# Bounded fetching
# ---------------------------------------------------------------------------
def _file_headers(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Browser-like headers: the JSON ``Accept`` of the API is overridden.

    ``identity`` encoding keeps the byte budget honest: the cap counts the
    bytes actually transferred, not a decompressed body.
    """
    headers = dict(REQUEST_HEADERS)
    headers["Accept"] = "*/*"
    headers["Accept-Encoding"] = "identity"
    if extra:
        headers.update(extra)
    return headers


def _session_get(url: str, **kwargs: Any) -> requests.Response:
    """GET through the pooled session, replacing a stale keep-alive socket once.

    Zenodo's CDN closes idle keep-alive connections, and ``_fetch_bytes`` closes
    partial ``stream=True`` responses as soon as its byte budget is met, so the
    next call can pull a dead socket out of ``HTTPAdapter``. Dropping the pool
    and retrying once turns that transient ``RemoteDisconnected`` into a normal
    response instead of an HTTP 502.
    """
    try:
        return HTTP_SESSION.get(url, **kwargs)
    except requests.ConnectionError:
        logger.info("Retrying %s after a stale keep-alive connection", url)
        HTTP_SESSION.close()
        return HTTP_SESSION.get(url, **kwargs)


def _fetch_bytes(url: str, limit: int) -> Tuple[bytes, bool]:
    """Read at most ``limit`` bytes and report whether more data exists.

    The request asks for ``limit + 1`` bytes through a Range header, so the
    repository sends only the preview window; a server that ignores Range still
    cannot push more than one extra chunk into memory.

    A stream that dies half-way (``ChunkedEncodingError`` / ``ConnectionError``)
    or that trickles past :data:`PREVIEW_FETCH_WALL_SECONDS` keeps the megabytes
    that already arrived and reports them truncated, so a three-minute
    ``IncompleteRead`` becomes a partial preview instead of a red error. Only a
    transfer that delivered nothing at all raises :class:`PreviewError`.
    """
    buffer = bytearray()
    deadline = time.monotonic() + PREVIEW_FETCH_WALL_SECONDS
    interruption = ""
    try:
        response = _session_get(
            url,
            headers=_file_headers({"Range": f"bytes=0-{limit}"}),
            stream=True,
            timeout=(PROBE_TIMEOUT, PREVIEW_TIMEOUT),
            allow_redirects=True,
        )
        if response.status_code == 416:
            # A server that rejects an over-long range still serves the file.
            response.close()
            response = _session_get(
                url,
                headers=_file_headers(),
                stream=True,
                timeout=(PROBE_TIMEOUT, PREVIEW_TIMEOUT),
                allow_redirects=True,
            )
        try:
            response.raise_for_status()
            for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                if not chunk:
                    continue
                buffer.extend(chunk)
                if len(buffer) > limit:
                    del buffer[limit:]
                    return bytes(buffer), True
                if time.monotonic() > deadline:
                    interruption = "the wall-clock deadline"
                    break
        finally:
            response.close()
    except (
        requests.exceptions.ChunkedEncodingError,
        requests.exceptions.ConnectionError,
    ) as exc:
        interruption = str(exc) or type(exc).__name__
    except requests.RequestException as exc:
        raise PreviewError(f"cannot fetch remote file: {exc}", 502) from exc
    if not interruption:
        return bytes(buffer), False
    if not buffer:
        raise PreviewError(f"cannot fetch remote file: {interruption}", 502)
    logger.info(
        "Partial preview read of %s after %s: kept %d byte(s)",
        url,
        interruption,
        len(buffer),
    )
    return bytes(buffer), True


def _decode(raw: bytes) -> str:
    """Decode UTF-8, falling back to latin-1 like the repository metadata."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="replace")


def _drop_incomplete_line(raw: bytes) -> bytes:
    """Cut a truncated stream back to its last complete line."""
    cut = raw.rfind(b"\n")
    return raw[: cut + 1] if cut >= 0 else raw


# ---------------------------------------------------------------------------
# Per-format previews
# ---------------------------------------------------------------------------
def _is_empty_row(cells: Iterable[Any]) -> bool:
    """A blank line or a row whose every cell is whitespace carries no data."""
    return not any(str(cell).strip() for cell in cells)


def _is_numeric_row(cells: List[str]) -> bool:
    """True when every non-empty cell of the row parses as a finite float.

    Headerless instrument dumps (``1901200000000,8.3321e-09``) would otherwise
    lose their first measurement to the column names.
    """
    seen = False
    for cell in cells:
        text = str(cell).strip()
        if not text:
            continue
        try:
            value = float(text)
        except ValueError:
            return False
        if not math.isfinite(value):
            return False
        seen = True
    return seen


def _header_columns(cells: List[Any]) -> List[str]:
    """A usable name for every column of the header row.

    Spreadsheets and instrument exports routinely leave trailing header cells
    blank (``["Unit: Chemical shift (ppm)", "", ""]``), which would otherwise
    render as empty Profile rows and nameless Chart axis options. A blank cell
    therefore gets the same ``Col N`` placeholder a headerless dump already uses.
    """
    columns: List[str] = []
    for index, cell in enumerate(cells):
        name = str(cell).strip()
        columns.append(name or f"Col {index + 1}")
    return columns


def _table_payload(
    grid: List[List[str]], truncated: bool, sheet_name: str = ""
) -> Dict[str, Any]:
    """Assemble the shared table payload from a header row plus data rows.

    CSV, TSV and XLSX all end up here, so the frontend Table, Profile, Chart and
    Map views behave identically whatever the container; ``_header_columns()``
    gives every column of the extracted header row a name, blank ones included.
    """
    headerless = bool(grid) and _is_numeric_row(grid[0])
    if headerless:
        columns = [f"Col {index + 1}" for index in range(len(grid[0]))]
        rows = [list(line) for line in grid]
    else:
        columns = _header_columns(grid[0]) if grid else []
        rows = [list(line) for line in grid[1:]]
    payload: Dict[str, Any] = {
        "kind": "table",
        "truncated": truncated,
        "headerless": headerless,
        "columns": columns,
        "rows": rows,
        "row_count_shown": len(rows),
    }
    if sheet_name:
        payload["sheet_name"] = sheet_name
    return payload


def _collect_grid(rows: Iterable[List[str]]) -> Tuple[List[List[str]], bool]:
    """Header row plus at most ``MAX_TABLE_ROWS`` data rows from a cell stream.

    The cap is checked *before* appending, so a file holding exactly 100 data
    rows is reported complete and only a real 101st row sets ``truncated``.
    """
    grid: List[List[str]] = []
    for record in rows:
        if _is_empty_row(record):
            continue
        if len(grid) > MAX_TABLE_ROWS:
            return grid, True
        grid.append([str(cell) for cell in record])
    return grid, False


def _parse_table_bytes(raw: bytes, truncated: bool, ext: str) -> Dict[str, Any]:
    """Header row plus at most 100 rows from an already bounded CSV/TSV buffer."""
    if truncated:
        raw = _drop_incomplete_line(raw)
    text = _decode(raw)

    delimiter = "\t" if ext == ".tsv" else ","
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        pass

    grid, capped = _collect_grid(csv.reader(io.StringIO(text), delimiter=delimiter))
    return _table_payload(grid, truncated or capped)


# ---------------------------------------------------------------------- XLSX
_XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_XLSX_SHEET_RE = re.compile(r"^xl/worksheets/sheet(\d+)\.xml$")
_XLSX_CELL_RE = re.compile(r"^([A-Z]+)")


def _xlsx_column_index(letters: str) -> int:
    """``A`` -> 0, ``Z`` -> 25, ``AA`` -> 26, so sparse cells stay aligned."""
    index = 0
    for char in letters:
        index = index * 26 + (ord(char) - 64)
    return index - 1


def _xlsx_shared_strings(book: zipfile.ZipFile) -> List[str]:
    """Values of ``xl/sharedStrings.xml``; absent in inline-string workbooks."""
    try:
        root = ET.fromstring(book.read("xl/sharedStrings.xml"))
    except (KeyError, ET.ParseError):
        return []
    return [
        "".join(node.text or "" for node in item.iter(_XLSX_NS + "t"))
        for item in root.iter(_XLSX_NS + "si")
    ]


def _xlsx_cell_text(cell: ET.Element, shared: List[str]) -> str:
    """Text of one cell: shared string, inline string, number, boolean, error."""
    cell_type = (cell.get("t") or "").strip()
    if cell_type == "inlineStr":
        return "".join(node.text or "" for node in cell.iter(_XLSX_NS + "t"))
    value = cell.find(_XLSX_NS + "v")
    text = value.text if value is not None and value.text is not None else ""
    if cell_type == "s":
        try:
            return shared[int(text)]
        except (IndexError, ValueError):
            return ""
    if cell_type == "b":
        return "TRUE" if text.strip() == "1" else "FALSE"
    return text


def _xlsx_first_sheet(book: zipfile.ZipFile) -> Tuple[str, str]:
    """Path and display name of the first worksheet, in workbook order."""
    paths = [name for name in book.namelist() if _XLSX_SHEET_RE.match(name)]
    if not paths:
        raise KeyError("xl/worksheets/sheet*.xml")
    paths.sort(key=lambda name: int(_XLSX_SHEET_RE.match(name).group(1)))
    name = ""
    try:
        workbook = ET.fromstring(book.read("xl/workbook.xml"))
        sheet = workbook.find(f"{_XLSX_NS}sheets/{_XLSX_NS}sheet")
        if sheet is not None:
            name = (sheet.get("name") or "").strip()
    except (KeyError, ET.ParseError):
        pass
    return paths[0], name or "Sheet 1"


def _parse_xlsx_bytes(raw: bytes, truncated: bool) -> Dict[str, Any]:
    """First worksheet of an ``.xlsx`` workbook as the shared table payload.

    ``.xlsx`` is a ZIP of XML parts, so the shared string table and one
    worksheet document are parsed with ``zipfile`` + ``xml.etree`` only: the
    Table, Profile, Chart and Map views then work without any third-party
    spreadsheet library.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as book:
            shared = _xlsx_shared_strings(book)
            path, sheet_name = _xlsx_first_sheet(book)
            worksheet = ET.fromstring(book.read(path))
    except (zipfile.BadZipFile, KeyError, ET.ParseError, OSError) as exc:
        logger.info("XLSX preview failed: %s", exc)
        return {"kind": "unsupported", "reason": BAD_XLSX_REASON}

    grid: List[List[str]] = []
    capped = False
    for row in worksheet.iter(_XLSX_NS + "row"):
        cells = row.findall(_XLSX_NS + "c")
        if not cells:
            continue
        line: List[str] = []
        for cell in cells:
            match = _XLSX_CELL_RE.match((cell.get("r") or "").strip())
            index = _xlsx_column_index(match.group(1)) if match else len(line)
            while len(line) < index:
                line.append("")
            line.append(_xlsx_cell_text(cell, shared))
        if _is_empty_row(line):
            continue
        if len(grid) > MAX_TABLE_ROWS:
            capped = True
            break
        grid.append(line)

    if grid:
        width = max(len(line) for line in grid)
        grid = [line + [""] * (width - len(line)) for line in grid]
    return _table_payload(grid, truncated or capped, sheet_name)


# ------------------------------------------------------------------ notebook
def _notebook_source(cell: Dict[str, Any]) -> str:
    """A cell's source, which nbformat stores as a list of lines or a string."""
    source = cell.get("source")
    if source is None:
        source = cell.get("input")
    if isinstance(source, list):
        return "".join(str(line) for line in source)
    return str(source or "")


def _notebook_language(notebook: Dict[str, Any]) -> str:
    """Fence language from ``metadata``, falling back to Python."""
    metadata = notebook.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    for key in ("kernelspec", "language_info"):
        block = metadata.get(key)
        block = block if isinstance(block, dict) else {}
        for field in ("language", "name"):
            value = str(block.get(field) or "").strip()
            if value:
                return value
    return "python"


def _parse_notebook_bytes(raw: bytes, truncated: bool) -> Dict[str, Any]:
    """A Jupyter notebook reassembled as Markdown for the existing viewer.

    Markdown cells stay verbatim and code cells become fenced blocks labelled
    with the notebook kernel language, so the XSS-safe Rendered|Raw viewer shows
    the narrative and the code without any notebook-specific frontend code.
    """
    text = _decode(raw)
    fallback = {
        "kind": "text",
        "format": "markdown",
        "truncated": truncated,
        "content": text,
    }
    try:
        notebook = json.loads(text)
    except ValueError:
        return fallback
    cells = notebook.get("cells") if isinstance(notebook, dict) else None
    if not isinstance(cells, list):
        return fallback

    language = _notebook_language(notebook)
    parts: List[str] = []
    for cell in cells:
        if not isinstance(cell, dict):
            continue
        source = _notebook_source(cell).strip("\n")
        if not source.strip():
            continue
        cell_type = str(cell.get("cell_type") or "")
        if cell_type == "markdown":
            parts.append(source)
        elif cell_type == "code":
            parts.append(f"```{language}\n{source}\n```")
        elif cell_type == "raw":
            parts.append(f"```\n{source}\n```")
    content = "\n\n".join(parts) or (
        "This notebook has no text or code cells to display."
    )
    return {
        "kind": "text",
        "format": "markdown",
        "truncated": truncated,
        "content": content,
    }


# ------------------------------------------------------------------ GeoJSON
#: Swisstopo approximate CH1903 -> WGS84 formulas are accurate to ~1 m, which is
#: far beyond what a Leaflet preview at country scale needs. Swiss datasets are
#: stored in metres (LV95: easting ~2.7 M, northing ~1.2 M; LV03: ~600 k/~200 k),
#: so plotting them as lon/lat would put the map in the Atlantic off Africa.
#: Web Mercator (``EPSG:3857``) and the British National Grid (``EPSG:27700``)
#: get the same treatment when a document declares them explicitly.
SWISS_LV95_BOUNDS = ((2480000.0, 2840000.0), (1070000.0, 1300000.0))
SWISS_LV03_BOUNDS = ((480000.0, 840000.0), (70000.0, 300000.0))
#: LV95 keeps the LV03 metres but adds a 2 000 000 / 1 000 000 offset, so the
#: approximate formulas (defined on LV03) need that shift removed first.
SWISS_LV95_OFFSET = (2000000.0, 1000000.0)


def _ch1903_to_wgs84(easting: float, northing: float) -> Tuple[float, float]:
    """Official Swisstopo approximate transformation: ``(lat, lon)`` in degrees."""
    y = (easting - 600000.0) / 1000000.0
    x = (northing - 200000.0) / 1000000.0
    latitude = (
        16.9023892
        + 3.238272 * x
        - 0.270978 * y * y
        - 0.002528 * x * x
        - 0.0447 * y * y * x
        - 0.0140 * x * x * x
    )
    longitude = (
        2.6779094
        + 4.728982 * y
        + 0.791484 * y * x
        + 0.1306 * y * x * x
        - 0.0436 * y * y * y
    )
    return latitude * 100.0 / 36.0, longitude * 100.0 / 36.0


def _swiss_epsg(easting: float, northing: float) -> str:
    """``"EPSG:2056"`` / ``"EPSG:21781"`` when a position falls in Swiss metres."""
    (e_low, e_high), (n_low, n_high) = SWISS_LV95_BOUNDS
    if e_low <= easting <= e_high and n_low <= northing <= n_high:
        return "EPSG:2056"
    (e_low, e_high), (n_low, n_high) = SWISS_LV03_BOUNDS
    if e_low <= easting <= e_high and n_low <= northing <= n_high:
        return "EPSG:21781"
    return ""


#: Web Mercator (``EPSG:3857``) is a sphere of this radius, so the inverse is exact.
WEB_MERCATOR_RADIUS = 6378137.0
#: British National Grid (``EPSG:27700``): Airy 1830 ellipsoid, transverse
#: Mercator on 49 N / 2 W, then the 7-parameter Helmert shift to WGS84. Good to
#: a few metres, far beyond what a Leaflet preview needs.
OSGB_AIRY_A = 6377563.396
OSGB_AIRY_B = 6356256.909
OSGB_FALSE_EASTING = 400000.0
OSGB_FALSE_NORTHING = -100000.0
OSGB_SCALE = 0.9996012717
OSGB_ORIGIN_LAT = math.radians(49.0)
OSGB_ORIGIN_LON = math.radians(-2.0)
OSGB_HELMERT_SHIFT = (446.448, -125.157, 542.060)  # metres
OSGB_HELMERT_ROTATION = (0.1502, 0.2470, 0.8421)   # arc-seconds
OSGB_HELMERT_SCALE = -20.4894e-6                   # parts per million
WGS84_SEMI_MAJOR = 6378137.0
WGS84_SEMI_MINOR = 6356752.314


def _web_mercator_to_wgs84(easting: float, northing: float) -> Tuple[float, float]:
    """``EPSG:3857`` metres -> ``(lat, lon)`` degrees (spherical inverse)."""
    longitude = easting / WEB_MERCATOR_RADIUS * 180.0 / math.pi
    latitude = (
        2.0 * math.atan(math.exp(northing / WEB_MERCATOR_RADIUS)) - math.pi / 2.0
    ) * 180.0 / math.pi
    return latitude, longitude


def _osgb36_to_wgs84(easting: float, northing: float) -> Tuple[float, float]:
    """``EPSG:27700`` metres -> ``(lat, lon)`` degrees on WGS84.

    Inverse transverse Mercator on the Airy 1830 ellipsoid followed by the
    standard 7-parameter Helmert transform, accurate to a few metres.
    """
    a, b = OSGB_AIRY_A, OSGB_AIRY_B
    e2 = 1.0 - (b * b) / (a * a)
    n = (a - b) / (a + b)
    n2, n3 = n * n, n * n * n
    latitude = OSGB_ORIGIN_LAT
    meridian = 0.0
    while northing - OSGB_FALSE_NORTHING - meridian >= 0.00001:
        latitude = (
            (northing - OSGB_FALSE_NORTHING - meridian) / (a * OSGB_SCALE)
            + latitude
        )
        ma = (1.0 + n + 1.25 * n2 + 1.25 * n3) * (latitude - OSGB_ORIGIN_LAT)
        mb = (
            3.0 * n + 3.0 * n2 + 2.625 * n3
        ) * math.sin(latitude - OSGB_ORIGIN_LAT) * math.cos(
            latitude + OSGB_ORIGIN_LAT
        )
        mc = (
            1.875 * n2 + 1.875 * n3
        ) * math.sin(2.0 * (latitude - OSGB_ORIGIN_LAT)) * math.cos(
            2.0 * (latitude + OSGB_ORIGIN_LAT)
        )
        md = (
            35.0 / 24.0 * n3
        ) * math.sin(3.0 * (latitude - OSGB_ORIGIN_LAT)) * math.cos(
            3.0 * (latitude + OSGB_ORIGIN_LAT)
        )
        meridian = b * OSGB_SCALE * (ma - mb + mc - md)

    sin_lat, cos_lat = math.sin(latitude), math.cos(latitude)
    tan_lat = math.tan(latitude)
    nu = a * OSGB_SCALE / math.sqrt(1.0 - e2 * sin_lat * sin_lat)
    rho = a * OSGB_SCALE * (1.0 - e2) / (1.0 - e2 * sin_lat * sin_lat) ** 1.5
    eta2 = nu / rho - 1.0
    d_e = easting - OSGB_FALSE_EASTING
    vii = tan_lat / (2.0 * rho * nu)
    viii = tan_lat * (5.0 + 3.0 * tan_lat ** 2 + eta2 - 9.0 * tan_lat ** 2 * eta2) / (
        24.0 * rho * nu ** 3
    )
    ix = tan_lat * (61.0 + 90.0 * tan_lat ** 2 + 45.0 * tan_lat ** 4) / (
        720.0 * rho * nu ** 5
    )
    x = 1.0 / (cos_lat * nu)
    xi = (nu / rho + 2.0 * tan_lat ** 2) / (6.0 * cos_lat * nu ** 3)
    xii = (5.0 + 28.0 * tan_lat ** 2 + 24.0 * tan_lat ** 4) / (
        120.0 * cos_lat * nu ** 5
    )
    xiia = (
        61.0 + 662.0 * tan_lat ** 2 + 1320.0 * tan_lat ** 4 + 720.0 * tan_lat ** 6
    ) / (5040.0 * cos_lat * nu ** 7)
    latitude = latitude - vii * d_e ** 2 + viii * d_e ** 4 - ix * d_e ** 6
    longitude = (
        OSGB_ORIGIN_LON + x * d_e - xi * d_e ** 3 + xii * d_e ** 5 - xiia * d_e ** 7
    )

    # Helmert OSGB36 -> WGS84 on cartesian coordinates.
    sin_lat, cos_lat = math.sin(latitude), math.cos(latitude)
    nu = a / math.sqrt(1.0 - e2 * sin_lat * sin_lat)
    x1 = nu * cos_lat * math.cos(longitude)
    y1 = nu * cos_lat * math.sin(longitude)
    z1 = nu * (1.0 - e2) * sin_lat
    tx, ty, tz = OSGB_HELMERT_SHIFT
    rx, ry, rz = (math.radians(value / 3600.0) for value in OSGB_HELMERT_ROTATION)
    scale = 1.0 + OSGB_HELMERT_SCALE
    x2 = tx + scale * x1 - rz * y1 + ry * z1
    y2 = ty + rz * x1 + scale * y1 - rx * z1
    z2 = tz - ry * x1 + rx * y1 + scale * z1

    e2_wgs = 1.0 - (WGS84_SEMI_MINOR * WGS84_SEMI_MINOR) / (
        WGS84_SEMI_MAJOR * WGS84_SEMI_MAJOR
    )
    p = math.hypot(x2, y2)
    latitude = math.atan2(z2, p * (1.0 - e2_wgs))
    for _ in range(4):
        nu = WGS84_SEMI_MAJOR / math.sqrt(1.0 - e2_wgs * math.sin(latitude) ** 2)
        latitude = math.atan2(z2 + e2_wgs * nu * math.sin(latitude), p)
    return math.degrees(latitude), math.degrees(math.atan2(y2, x2))


def _reproject_positions(
    node: Any, found: set, code: str = "", convert: Any = None
) -> None:
    """Rewrite every ``[easting, northing]`` pair of one coordinates array.

    With a declared ``convert`` (``(easting, northing) -> (lat, lon)`` reported
    as ``code``) every position is transformed; without one, Swiss LV95/LV03
    metres are still recognised per point, exactly as before.
    """
    if not isinstance(node, list) or not node:
        return
    head = node[0]
    if isinstance(head, (int, float)) and not isinstance(head, bool):
        if len(node) >= 2 and isinstance(node[1], (int, float)):
            easting, northing = float(node[0]), float(node[1])
            if convert is None:
                detected = _swiss_epsg(easting, northing)
                if not detected:
                    return
                if detected == "EPSG:2056":
                    easting -= SWISS_LV95_OFFSET[0]
                    northing -= SWISS_LV95_OFFSET[1]
                latitude, longitude = _ch1903_to_wgs84(easting, northing)
                code = detected
            else:
                latitude, longitude = convert(easting, northing)
            node[0], node[1] = longitude, latitude
            found.add(code)
        return
    for child in node:
        _reproject_positions(child, found, code, convert)


def _reproject_geometry(
    geometry: Any, found: set, code: str = "", convert: Any = None
) -> None:
    """Reproject one geometry, recursing into a ``GeometryCollection``."""
    if not isinstance(geometry, dict):
        return
    if geometry.get("type") == "GeometryCollection":
        for child in geometry.get("geometries") or []:
            _reproject_geometry(child, found, code, convert)
        return
    _reproject_positions(geometry.get("coordinates"), found, code, convert)


#: EPSG codes the Swisstopo approximate formulas can transform, and the names
#: that identify the same datum when a file declares ``CH1903`` instead of a code.
SWISS_CRS_CODES = frozenset({"2056", "21781"})
SWISS_CRS_NAMES = ("ch1903", "lv95", "lv03", "swiss")
#: Declared projected CRS codes/names with an exact built-in inverse.
WEB_MERCATOR_CRS_CODES = frozenset({"3857"})
WEB_MERCATOR_CRS_NAMES = ("web mercator", "pseudo-mercator")
OSGB_CRS_CODES = frozenset({"27700"})
OSGB_CRS_NAMES = ("osgb36", "british national grid")
#: Declared CRS names whose coordinates are **already** longitude/latitude:
#: nothing to transform and no warning to show, even though the code is not Swiss.
GEOGRAPHIC_CRS_CODES = frozenset({"4326", "4258", "4979"})
GEOGRAPHIC_CRS_NAMES = ("crs84", "wgs 84", "wgs84")
_CRS_DIGITS_RE = re.compile(r"\d{4,5}")


def _geojson_crs_name(geojson: Dict[str, Any]) -> str:
    """Declared CRS name of a GeoJSON document, ``""`` when it declares none.

    Both spellings found in the wild are accepted: the GeoJSON 2008 member
    ``{"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::27700"}}``
    and the older shorthand ``{"type": "EPSG", "properties": {"code": 2056}}``.
    """
    crs = geojson.get("crs")
    if isinstance(crs, str):
        return crs.strip()
    if isinstance(crs, dict):
        properties = crs.get("properties")
        if isinstance(properties, dict):
            name = properties.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
            code = properties.get("code")
            if isinstance(code, (int, str)) and str(code).strip():
                return f"EPSG:{code}"
        if isinstance(crs.get("code"), (int, str)) and str(crs["code"]).strip():
            return f"EPSG:{crs['code']}"
    return ""


def _classify_geojson_crs(name: str) -> str:
    """``"none"``, ``"swiss"``, ``"webmercator"``, ``"osgb36"``, ``"geographic"``
    or ``"foreign"`` for one CRS name.
    """
    if not name:
        return "none"
    folded = name.casefold()
    if any(marker in folded for marker in SWISS_CRS_NAMES):
        return "swiss"
    codes = set(_CRS_DIGITS_RE.findall(folded))
    if codes & SWISS_CRS_CODES:
        return "swiss"
    if codes & WEB_MERCATOR_CRS_CODES or any(
        marker in folded for marker in WEB_MERCATOR_CRS_NAMES
    ):
        return "webmercator"
    if codes & OSGB_CRS_CODES or any(
        marker in folded for marker in OSGB_CRS_NAMES
    ):
        return "osgb36"
    if codes & GEOGRAPHIC_CRS_CODES or any(
        marker in folded for marker in GEOGRAPHIC_CRS_NAMES
    ):
        return "geographic"
    return "foreign"


def _transform_geojson(geojson: Dict[str, Any]) -> Tuple[List[str], str]:
    """Project declared projected geometries to WGS84 in place.

    Returns ``(reprojected_codes, unsupported_crs)``. Only the CRS this module
    has an inverse for are rewritten: Swiss LV95/LV03 (``2056`` / ``21781`` /
    ``CH1903``, also recognised per point when the document declares no CRS),
    Web Mercator (``3857``) and the British National Grid (``27700``) when a
    document declares them explicitly. Any other declared projected CRS is never
    guessed — its name is returned instead so the viewer can explain why the map
    is not authoritative. A geographic declaration (``CRS84``, ``EPSG:4326``)
    needs no warning: the coordinates are already what Leaflet expects.
    """
    crs_name = _geojson_crs_name(geojson)
    declared = _classify_geojson_crs(crs_name)
    if declared == "foreign":
        return [], crs_name
    if declared == "geographic":
        return [], ""

    found: set = set()
    code = ""
    convert = None
    if declared == "webmercator":
        code, convert = "EPSG:3857", _web_mercator_to_wgs84
    elif declared == "osgb36":
        code, convert = "EPSG:27700", _osgb36_to_wgs84

    def visit(node: Any) -> None:
        if not isinstance(node, dict):
            return
        node_type = node.get("type")
        if node_type == "FeatureCollection":
            for feature in node.get("features") or []:
                visit(feature)
        elif node_type == "Feature":
            _reproject_geometry(node.get("geometry"), found, code, convert)
        else:
            _reproject_geometry(node, found, code, convert)

    visit(geojson)
    return sorted(found), ""


def _geojson_payload(
    geojson: Dict[str, Any], truncated_preview: bool = False
) -> Dict[str, Any]:
    """Assemble the ``kind: geojson`` payload shared by parsed and recovered docs."""
    payload: Dict[str, Any] = {"kind": "geojson", "geojson": geojson}
    features = geojson.get("features")
    if isinstance(features, list) and len(features) > MAX_GEOJSON_FEATURES:
        payload["feature_count"] = len(features)
        payload["features_shown"] = MAX_GEOJSON_FEATURES
        geojson["features"] = features[:MAX_GEOJSON_FEATURES]
    reprojected, unsupported_crs = _transform_geojson(geojson)
    if reprojected:
        payload["reprojected_from"] = reprojected
    if unsupported_crs:
        payload["unsupported_crs"] = unsupported_crs
    if truncated_preview:
        payload["features_shown"] = len(geojson.get("features") or [])
        payload["truncated_preview"] = True
        # The recovered payload never took the ``truncated`` path through
        # ``_build_preview_payload()``, so the budget is attached here: the
        # viewer banner formats it instead of hardcoding the map limit.
        payload["byte_limit"] = MAX_GEOJSON_BYTES
    return payload


#: ``"features"`` opening the array of a FeatureCollection.
_GEOJSON_FEATURES_RE = re.compile(r'"features"\s*:\s*\[')


def _geojson_head(head_text: str) -> Dict[str, Any]:
    """Parse the members declared before ``"features"`` (``type``, ``crs``, …)."""
    head = head_text.strip().rstrip(",").rstrip()
    if not head.startswith("{"):
        return {}
    try:
        parsed = json.loads(head + ', "features": []}')
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _recover_geojson_collection(
    text: str, ext: str = ""
) -> Optional[Dict[str, Any]]:
    """Rebuild a FeatureCollection from a GeoJSON buffer cut by the byte budget.

    A 40 MB FeatureCollection truncated at :data:`MAX_GEOJSON_BYTES` can never be
    valid JSON, yet its ``"features": [`` array is a flat list of objects:
    scanning it with
    ``json.JSONDecoder().raw_decode()`` recovers every **complete** Feature before
    the cut (up to :data:`MAX_GEOJSON_FEATURES`), so a massive file still reaches
    the Leaflet map instead of degrading to a text dump. ``type`` and ``crs``
    travel before the features, so they are read from the surviving head.

    Returns ``None`` when the document is not a FeatureCollection or when the
    buffer ends inside the first feature (nothing complete to show).
    """
    match = _GEOJSON_FEATURES_RE.search(text)
    if match is None:
        return None
    head = _geojson_head(text[: match.start()])
    is_collection = (
        head.get("type") == "FeatureCollection"
        or str(ext).casefold() == ".geojson"
    )
    if not is_collection:
        return None

    decoder = json.JSONDecoder()
    features: List[Any] = []
    index = match.end()
    length = len(text)
    while len(features) < MAX_GEOJSON_FEATURES and index < length:
        while index < length and text[index] in " \t\r\n,":
            index += 1
        if index >= length or text[index] == "]":
            break
        try:
            value, index = decoder.raw_decode(text, index)
        except ValueError:
            break  # the byte budget landed inside this feature
        if isinstance(value, dict):
            features.append(value)
    if not features:
        return None

    collection: Dict[str, Any] = {"type": "FeatureCollection", "features": features}
    if isinstance(head.get("crs"), (dict, str)):
        collection["crs"] = head["crs"]
    return collection


def _parse_structured_bytes(
    raw: bytes, truncated: bool, ext: str = ""
) -> Dict[str, Any]:
    """JSON/GeoJSON from a bounded buffer; unparsable input degrades to text.

    A `.geojson` cut at the byte budget can never be parsed as one JSON document,
    so its ``"features"`` array is scanned incrementally instead
    (:func:`_recover_geojson_collection`): a FeatureCollection truncated at
    :data:`MAX_GEOJSON_BYTES` still renders on the map with the features recovered
    before the cut and a ``truncated_preview`` banner. Only a file that yields no
    complete Feature at all falls back to text, flagged with ``geojson_truncated``
    so the viewer can explain that the map preview limit — not the file — is what
    hides the geometry.

    A parsed GeoJSON is additionally sampled to :data:`MAX_GEOJSON_FEATURES`
    features and reprojected when its coordinates are Swiss LV95/LV03 metres (and
    the document declares no other CRS), or when it declares Web Mercator or the
    British National Grid, so both a 4 000-polygon survey export and a Swisstopo
    dataset still reach the Leaflet map.
    """
    text = _decode(raw)
    try:
        parsed = json.loads(text)
    except ValueError:
        if truncated:
            recovered = _recover_geojson_collection(text, ext)
            if recovered is not None:
                return _geojson_payload(recovered, truncated_preview=True)
        fallback: Dict[str, Any] = {
            "kind": "text",
            "truncated": truncated,
            "content": text,
        }
        if truncated and str(ext).casefold() == ".geojson":
            fallback["geojson_truncated"] = True
        return fallback
    if isinstance(parsed, dict) and parsed.get("type") in GEOJSON_TYPES:
        return _geojson_payload(parsed)
    return {
        "kind": "json",
        "content": json.dumps(parsed, indent=2, ensure_ascii=False),
    }


def _parse_text_bytes(raw: bytes, truncated: bool) -> Dict[str, Any]:
    """Plain text, Markdown or YAML from an already bounded buffer."""
    return {"kind": "text", "truncated": truncated, "content": _decode(raw)}


def _render_bytes(
    kind: str, raw: bytes, truncated: bool, filename: str
) -> Dict[str, Any]:
    """Render an already bounded buffer through the registry handler."""
    if kind == "table":
        return _parse_table_bytes(raw, truncated, file_extension(filename))
    if kind == "xlsx":
        return _parse_xlsx_bytes(raw, truncated)
    if kind == "notebook":
        return _parse_notebook_bytes(raw, truncated)
    if kind == "structured":
        return _parse_structured_bytes(raw, truncated, file_extension(filename))
    if kind == "tiff":
        return _parse_tiff_bytes(raw, truncated)
    return _parse_text_bytes(raw, truncated)


def _build_preview_payload(payload: Dict[str, Any], limit: int) -> Dict[str, Any]:
    """Attach the byte budget to a payload the byte limit actually cut.

    The viewer derives its truncation banner from ``byte_limit`` instead of
    hardcoding "256 KB", so a text file (256 KB) and a GeoJSON document (2 MB)
    both report the number that really applies. Complete payloads carry no
    budget at all: nothing was dropped, so there is nothing to explain.
    """
    if limit > 0 and payload.get("truncated"):
        payload["byte_limit"] = int(limit)
    return payload


def _preview_bytes(
    url: str, kind: str, limit: int, filename: str
) -> Dict[str, Any]:
    """Fetch one direct file under its registry byte budget and render it."""
    raw, truncated = _fetch_bytes(url, limit)
    payload = _render_bytes(kind, raw, truncated, filename)
    return _build_preview_payload(payload, limit)


def _preview_pdf(url: str) -> Dict[str, Any]:
    """Inline a direct PDF as base64 instead of hot-linking its URL.

    Zenodo answers its ``/content`` endpoints with ``Content-Disposition:
    attachment``, so an ``<iframe src="https://…">`` would start a download
    instead of rendering the document. The bytes are therefore read under the
    same 8 MB budget a PDF inside an archive gets, and the overlay turns them
    into a Blob URL the native viewer can paginate without any plugin.
    """
    raw, truncated = _fetch_bytes(url, MAX_INNER_PDF_BYTES)
    if truncated:
        limit_mb = MAX_INNER_PDF_BYTES // 1048576
        return {
            "kind": "unsupported",
            "reason": (
                f"PDF exceeds the {limit_mb} MB inline preview limit "
                "— download original to view"
            ),
        }
    return {
        "kind": "pdf",
        "content_base64": base64.b64encode(raw).decode("ascii"),
        "byte_size": len(raw),
    }


class _HttpRangeFile(io.RawIOBase):
    """Read-only, seekable file object backed by HTTP ``Range`` requests.

    ``zipfile.ZipFile`` only needs the end-of-central-directory record and the
    central directory itself. A single read-ahead block turns the dozens of
    tiny sequential reads of the central directory into a handful of Range
    requests, so a multi-gigabyte archive is never downloaded.
    """

    def __init__(self, url: str, size: int) -> None:
        super().__init__()
        self._url = url
        self._size = int(size)
        self._pos = 0
        self._buffer = b""
        self._buffer_start = 0
        self._transferred = 0

    # -- io.RawIOBase contract -------------------------------------------
    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self._size + offset
        else:
            raise ValueError(f"invalid whence: {whence}")
        if target < 0:
            raise ValueError("negative seek position")
        self._pos = target
        return self._pos

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = min(self._size - self._pos, MAX_UNBOUNDED_READ)
        if size <= 0 or self._pos >= self._size:
            return b""
        size = min(size, self._size - self._pos)
        offset = self._pos - self._buffer_start
        if not self._buffer or offset < 0 or offset + size > len(self._buffer):
            span = max(size, min(READ_AHEAD_BYTES, self._size))
            start = self._pos
            if self._size - self._pos < span:
                start = max(0, self._size - span)
            end = min(start + span, self._size) - 1
            self._buffer = self._read_range(start, end)
            self._buffer_start = start
            offset = self._pos - start
        data = self._buffer[offset : offset + size]
        self._pos += len(data)
        return data

    def readinto(self, buffer: Any) -> int:
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)

    def close(self) -> None:
        self._buffer = b""
        super().close()

    # -- HTTP -------------------------------------------------------------
    def _read_range(self, start: int, end: int) -> bytes:
        headers = _file_headers({"Range": f"bytes={start}-{end}"})
        try:
            response = _session_get(
                self._url,
                headers=headers,
                stream=True,
                timeout=(PROBE_TIMEOUT, PREVIEW_TIMEOUT),
            )
            try:
                expected = end - start + 1
                if response.status_code == 206:
                    body = response.content
                elif response.status_code == 200 and start == 0:
                    # Some CDNs answer a 0..(size-1) range that spans a small
                    # whole file with 200 instead of 206; that is still exactly
                    # the block, provided this really is the complete file.
                    length = response.headers.get("Content-Length") or ""
                    if length != str(self._size):
                        raise OSError("server ignored the Range request")
                    body = response.content
                else:
                    raise OSError(
                        f"range request failed with HTTP {response.status_code}"
                    )
                if len(body) != expected:
                    raise OSError(
                        f"range request returned {len(body)} bytes, expected {expected}"
                    )
                self._transferred += len(body)
                if self._transferred > MAX_ZIP_BYTES:
                    raise PreviewError(
                        "archive has too many entries to list in the browser "
                        f"({MAX_ZIP_BYTES // 1048576} MB of metadata budget)",
                        413,
                    )
                return body
            finally:
                response.close()
        except requests.RequestException as exc:
            raise OSError(f"range request failed: {exc}") from exc


# ---------------------------------------------------------------------- TIFF
#: IFD tags the metadata card reads. Everything else is ignored, so an unusual
#: private tag can never derail the parse.
_TIFF_TAGS = {
    256: "width",
    257: "height",
    258: "bits_per_sample",
    259: "compression",
    262: "photometric",
    273: "strip_offsets",
    277: "samples_per_pixel",
    278: "rows_per_strip",
    279: "strip_byte_counts",
    284: "planar_configuration",
    317: "predictor",
    322: "tile_width",
    323: "tile_length",
    324: "tile_offsets",
    325: "tile_byte_counts",
    339: "sample_format",
    33550: "model_pixel_scale",
    33922: "model_tiepoint",
    34735: "geo_key_directory",
}
#: TIFF field types -> ``struct`` code and byte width of one value.
_TIFF_FIELD_TYPES = {
    1: ("B", 1),    # BYTE
    2: ("c", 1),    # ASCII
    3: ("H", 2),    # SHORT
    4: ("I", 4),    # LONG
    6: ("b", 1),    # SBYTE
    7: ("B", 1),    # UNDEFINED
    8: ("h", 2),    # SSHORT
    9: ("i", 4),    # SLONG
    11: ("f", 4),   # FLOAT
    12: ("d", 8),   # DOUBLE
    16: ("Q", 8),   # LONG8 (BigTIFF satellite products)
}
TIFF_COMPRESSION_NAMES = {
    1: "uncompressed",
    5: "LZW",
    6: "JPEG (old-style)",
    7: "JPEG",
    8: "Deflate",
    32773: "PackBits",
    32946: "Deflate",
    50000: "ZSTD",
    50001: "WebP",
}
#: The in-browser decoder covers the shapes scientific rasters actually use.
TIFF_DECODABLE_COMPRESSIONS = (1, 8, 32773, 32946)
TIFF_PHOTOMETRIC_NAMES = {
    0: "WhiteIsZero (grayscale)",
    1: "BlackIsZero (grayscale)",
    2: "RGB",
    3: "Palette",
    5: "CMYK",
    6: "YCbCr",
    8: "CIELab",
}


class _TiffUndecodable(Exception):
    """The header is readable but the raster cannot be expanded in pure Python."""


def _tiff_read_fields(raw: bytes) -> Dict[int, Any]:
    """Parse IFD0 into ``{tag_number: value or list of values}`` with ``struct``.

    Only the first IFD is needed: strips, tiles, dimensions and the GeoTIFF keys
    of an ordinary ``.tif`` all live there, and a multi-page container keeps its
    remaining frames behind the same offsets. Values stored out of line that fall
    outside the fetched bytes are skipped instead of aborting the parse, which is
    what lets a bounded prefix still describe a 4 GB raster.
    """
    if len(raw) < 8:
        raise ValueError("too few bytes for a TIFF header")
    if raw[:4] == b"II\x2a\x00":
        endian = "<"
    elif raw[:4] == b"MM\x00\x2a":
        endian = ">"
    else:
        raise ValueError("not a TIFF (unexpected byte-order marker)")

    ifd_offset = struct.unpack(endian + "I", raw[4:8])[0]
    if ifd_offset + 2 > len(raw):
        raise ValueError("IFD offset lies beyond the fetched bytes")
    entry_count = struct.unpack(endian + "H", raw[ifd_offset:ifd_offset + 2])[0]

    fields: Dict[int, Any] = {}
    for index in range(entry_count):
        start = ifd_offset + 2 + index * 12
        if start + 12 > len(raw):
            break
        tag, field_type, value_count = struct.unpack(
            endian + "HHI", raw[start:start + 8]
        )
        unit = _TIFF_FIELD_TYPES.get(field_type)
        if unit is None or tag not in _TIFF_TAGS:
            continue
        code, width = unit
        total = width * value_count
        if total <= 4:
            payload = raw[start + 8:start + 8 + total]
        else:
            offset = struct.unpack(endian + "I", raw[start + 8:start + 12])[0]
            payload = raw[offset:offset + total]
        if len(payload) < total:
            continue
        if field_type == 2:
            fields[tag] = payload.split(b"\x00")[0].decode("latin-1")
        else:
            values = list(struct.unpack(endian + code * value_count, payload))
            fields[tag] = values[0] if value_count == 1 else values
    return fields



_RANGE_TOTAL_RE = re.compile(r"bytes\s+\d+-\d+/(\d+)", re.IGNORECASE)


def _tiff_number(fields: Dict[int, Any], tag: int, default: float = 0) -> float:
    value = fields.get(tag, default)
    if isinstance(value, list):
        value = value[0] if value else default
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _tiff_numbers(fields: Dict[int, Any], tag: int) -> List[float]:
    value = fields.get(tag)
    if value is None:
        return []
    values = value if isinstance(value, list) else [value]
    return [float(item) for item in values if isinstance(item, (int, float))]


def _tiff_epsg(fields: Dict[int, Any]) -> Optional[int]:
    """ProjectedCSTypeGeoKey / GeographicTypeGeoKey of a GeoTIFF, when inline."""
    keys = _tiff_numbers(fields, 34735)
    for index in range(4, len(keys) - 3, 4):
        key_id, location, _count, value = keys[index:index + 4]
        if int(key_id) in (2048, 3072) and int(location) == 0 and value:
            return int(value)
    return None


def _tiff_metadata(fields: Dict[int, Any]) -> Dict[str, Any]:
    """The compact metadata card: dimensions, depth, channels, compression, CRS."""
    bits = [int(value) for value in _tiff_numbers(fields, 258)] or [8]
    channels = int(_tiff_number(fields, 277, len(bits))) or len(bits)
    compression = int(_tiff_number(fields, 259, 1)) or 1
    photometric = int(_tiff_number(fields, 262, 1))
    width = int(_tiff_number(fields, 256, 0))
    height = int(_tiff_number(fields, 257, 0))
    metadata: Dict[str, Any] = {
        "width": width,
        "height": height,
        "pixel_count": width * height,
        "bit_depth": bits[0],
        "bits_per_sample": bits,
        "channels": channels,
        "samples_per_pixel": channels,
        "compression": TIFF_COMPRESSION_NAMES.get(compression, f"code {compression}"),
        "compression_code": compression,
        "compression_supported": compression in TIFF_DECODABLE_COMPRESSIONS,
        "photometric": TIFF_PHOTOMETRIC_NAMES.get(photometric, f"code {photometric}"),
        "planar": "chunky" if int(_tiff_number(fields, 284, 1)) == 1 else "planar",
        "tiled": 324 in fields,
        "geotiff": False,
    }
    scale = _tiff_numbers(fields, 33550)
    tiepoint = _tiff_numbers(fields, 33922)
    epsg = _tiff_epsg(fields)
    if scale or tiepoint or epsg:
        metadata["geotiff"] = True
        if scale:
            metadata["pixel_scale"] = [round(value, 6) for value in scale[:3]]
        if tiepoint:
            metadata["tiepoint"] = [round(value, 4) for value in tiepoint[:6]]
        if epsg:
            metadata["epsg"] = epsg
    return metadata


def _packbits_decode(data: bytes) -> bytes:
    """PackBits (TIFF compression 32773): run-length packing, 127/-127 header."""
    out = bytearray()
    index = 0
    length = len(data)
    while index < length:
        header = data[index]
        index += 1
        if header < 128:                      # literal run of header + 1 bytes
            end = index + header + 1
            out.extend(data[index:end])
            index = end
        elif header > 128:                    # repeat the next byte 257 - header
            if index >= length:
                break
            out.extend(bytes([data[index]]) * (257 - header))
            index += 1
        # header == 128 is a no-op
    return bytes(out)


def _tiff_strip_bytes(data: bytes, compression: int) -> bytes:
    """Inflate one strip/tile according to its compression tag."""
    if compression == 1:
        return data
    if compression in (8, 32946):
        try:
            return zlib.decompress(data)
        except zlib.error:
            try:
                return zlib.decompress(data, -15)   # raw deflate stream
            except zlib.error as exc:
                raise _TiffUndecodable(f"corrupt Deflate strip: {exc}") from exc
    return _packbits_decode(data)


def _tiff_undo_predictor(
    data: bytes, rows: int, stride: int, channels: int, endian: str, sample_bytes: int
) -> bytes:
    """Reverse horizontal differencing (predictor 2) row by row."""
    out = bytearray(data[: rows * stride])
    if sample_bytes == 1:
        for row in range(rows):
            base = row * stride
            for index in range(base + channels, base + stride):
                out[index] = (out[index] + out[index - channels]) & 0xFF
        return bytes(out)
    for row in range(rows):
        base = row * stride
        values = list(
            struct.unpack(endian + "H" * (stride // 2), bytes(out[base:base + stride]))
        )
        for index in range(channels, len(values)):
            values[index] = (values[index] + values[index - channels]) & 0xFFFF
        out[base:base + stride] = struct.pack(endian + "H" * len(values), *values)
    return bytes(out)


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    """One PNG chunk: length, tag, payload and its CRC-32."""
    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    )


def _png_bytes(width: int, height: int, channels: int, pixels: bytes) -> bytes:
    """Encode an 8-bit grayscale, gray+alpha, RGB or RGBA raster as a PNG.

    ``zlib`` and ``struct`` are enough: no imaging library is involved, and a
    browser renders the result as a plain ``data:image/png`` URI.
    """
    colour_type = {1: 0, 2: 4, 3: 2, 4: 6}[channels]
    stride = width * channels
    rows = b"".join(
        b"\x00" + pixels[row * stride:(row + 1) * stride] for row in range(height)
    )
    header = struct.pack(">IIBBBBB", width, height, 8, colour_type, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(rows, 6))
        + _png_chunk(b"IEND", b"")
    )


def _tiff_blit_strips(
    raw: bytes,
    fields: Dict[int, Any],
    pixels: bytearray,
    height: int,
    stride: int,
    channels: int,
    sample_bytes: int,
    endian: str,
    compression: int,
    predictor: int,
) -> None:
    """Copy every decoded strip into the raster buffer at its row offset."""
    offsets = [int(value) for value in _tiff_numbers(fields, 273)]
    counts = [int(value) for value in _tiff_numbers(fields, 279)]
    rows_per_strip = int(_tiff_number(fields, 278, height)) or height
    rows_per_strip = max(1, min(rows_per_strip, height))
    for index, offset in enumerate(offsets):
        count = counts[index] if index < len(counts) else 0
        rows = min(rows_per_strip, height - index * rows_per_strip)
        if count <= 0 or rows <= 0:
            continue
        data = _tiff_strip_bytes(raw[offset:offset + count], compression)
        needed = rows * stride
        if len(data) < needed:
            raise _TiffUndecodable("a strip is shorter than its declared dimensions")
        if predictor == 2:
            data = _tiff_undo_predictor(
                data, rows, stride, channels, endian, sample_bytes
            )
        start = index * rows_per_strip * stride
        pixels[start:start + needed] = data[:needed]


def _tiff_blit_tiles(
    raw: bytes,
    fields: Dict[int, Any],
    pixels: bytearray,
    width: int,
    height: int,
    stride: int,
    channels: int,
    sample_bytes: int,
    endian: str,
    compression: int,
    predictor: int,
) -> None:
    """Blit each decoded tile into the raster buffer (satellite/product layout)."""
    tile_width = int(_tiff_number(fields, 322, 0))
    tile_length = int(_tiff_number(fields, 323, 0))
    if tile_width <= 0 or tile_length <= 0:
        raise _TiffUndecodable("tiled TIFF without tile dimensions")
    offsets = [int(value) for value in _tiff_numbers(fields, 324)]
    counts = [int(value) for value in _tiff_numbers(fields, 325)]
    tile_stride = tile_width * channels * sample_bytes
    across = max(1, (width + tile_width - 1) // tile_width)
    for index, offset in enumerate(offsets):
        count = counts[index] if index < len(counts) else 0
        if count <= 0:
            continue
        data = _tiff_strip_bytes(raw[offset:offset + count], compression)
        if predictor == 2:
            data = _tiff_undo_predictor(
                data, tile_length, tile_stride, channels, endian, sample_bytes
            )
        tile_row, tile_column = divmod(index, across)
        copy_width = min(tile_width, width - tile_column * tile_width) * (
            channels * sample_bytes
        )
        for row in range(tile_length):
            dest_row = tile_row * tile_length + row
            if dest_row >= height:
                break
            source = row * tile_stride
            if source + copy_width > len(data):
                raise _TiffUndecodable("a tile is shorter than its declared dimensions")
            dest = (
                dest_row * stride + tile_column * tile_width * channels * sample_bytes
            )
            pixels[dest:dest + copy_width] = data[source:source + copy_width]


def _tiff_raster(
    raw: bytes, fields: Dict[int, Any], metadata: Dict[str, Any]
) -> Tuple[bytes, str]:
    """Decode the strips/tiles of a TIFF into PNG bytes plus a rendering note."""
    width = int(metadata["width"])
    height = int(metadata["height"])
    channels = int(metadata["channels"])
    depth = int(metadata["bit_depth"])
    compression = int(metadata["compression_code"])

    if width <= 0 or height <= 0:
        raise _TiffUndecodable("the header carries no usable dimensions")
    if depth not in (8, 16):
        raise _TiffUndecodable(f"{depth}-bit samples are not decoded in the browser")
    if channels not in (1, 2, 3, 4):
        raise _TiffUndecodable(
            f"{channels} samples per pixel is not a supported colour layout"
        )
    if compression not in TIFF_DECODABLE_COMPRESSIONS:
        raise _TiffUndecodable(
            f"{metadata['compression']} compression cannot be expanded in pure Python"
        )
    if metadata["planar"] != "chunky":
        raise _TiffUndecodable(
            "band-separated (planar) TIFF is not decoded in the browser"
        )
    if int(_tiff_number(fields, 262, 1)) not in (0, 1, 2):
        raise _TiffUndecodable(
            f"{metadata['photometric']} samples need a colour-mapping step the "
            "browser preview does not implement"
        )
    if width * height > MAX_TIFF_PIXELS:
        raise _TiffUndecodable(
            f"{width}×{height} px exceeds the in-browser decode budget"
        )

    endian = "<" if raw[:2] == b"II" else ">"
    sample_bytes = depth // 8
    stride = width * channels * sample_bytes
    pixels = bytearray(height * stride)
    predictor = int(_tiff_number(fields, 317, 1))

    if 324 in fields:
        _tiff_blit_tiles(
            raw, fields, pixels, width, height, stride, channels,
            sample_bytes, endian, compression, predictor,
        )
    else:
        _tiff_blit_strips(
            raw, fields, pixels, height, stride, channels,
            sample_bytes, endian, compression, predictor,
        )

    colour_samples = channels - 1 if channels in (2, 4) else channels
    if sample_bytes == 2:
        values = struct.unpack(
            endian + "H" * (height * width * channels), bytes(pixels)
        )
        colour = [
            value
            for index, value in enumerate(values)
            if index % channels < colour_samples
        ]
        low, high = (min(colour), max(colour)) if colour else (0, 65535)
        span = (high - low) or 1
        stretched = bytearray(len(values))
        for index, value in enumerate(values):
            if index % channels < colour_samples:
                stretched[index] = int(round((value - low) * 255 / span))
            else:
                stretched[index] = value >> 8
        raster = bytes(stretched)
        note = f"16-bit samples normalised from {low}..{high} to 0..255."
    else:
        raster = bytes(pixels)
        note = "8-bit samples rendered as stored."

    if int(_tiff_number(fields, 262, 1)) == 0:
        inverted = bytearray(raster)
        for index in range(0, len(inverted), channels):
            for channel in range(colour_samples):
                inverted[index + channel] = 255 - inverted[index + channel]
        raster = bytes(inverted)
        note += " WhiteIsZero photometric inverted."

    return _png_bytes(width, height, channels, raster), note


def _parse_tiff_bytes(raw: bytes, truncated: bool = False) -> Dict[str, Any]:
    """Header card for any TIFF, plus a PNG preview when the raster is decodable."""
    try:
        fields = _tiff_read_fields(raw)
    except (ValueError, struct.error) as exc:
        return {
            "kind": "unsupported",
            "reason": f"Cannot read the TIFF header: {exc}",
            "truncated": truncated,
        }

    metadata = _tiff_metadata(fields)
    payload: Dict[str, Any] = {"kind": "tiff", "metadata": metadata}
    try:
        png, note = _tiff_raster(raw, fields, metadata)
    except _TiffUndecodable as exc:
        payload["reason"] = (
            f"{exc} — the extracted header metadata is shown instead; download the "
            "original for full-resolution viewing."
        )
        return payload

    payload["image_url"] = "data:image/png;base64," + base64.b64encode(png).decode(
        "ascii"
    )
    payload["note"] = note
    return payload


def _preview_tiff(url: str) -> Dict[str, Any]:
    """Preview a TIFF/GeoTIFF: decoded raster when small, header card otherwise.

    The full file is only read when it fits the inline budget. A larger raster is
    described from a 1 MB prefix instead, so a 4 GB satellite scene still answers
    with its dimensions, depth, compression and GeoTIFF keys after one small
    range request.
    """
    size = _remote_file_size(url)
    if size and size > MAX_TIFF_INLINE_BYTES:
        raw, _ = _fetch_bytes(url, TIFF_HEADER_PREFIX_BYTES)
        payload = _parse_tiff_bytes(raw, True)
        payload["file_bytes"] = size
        if "image_url" not in payload:
            payload["reason"] = (
                f"TIFF is {human_size(size)} — beyond the "
                f"{MAX_TIFF_INLINE_BYTES // 1048576} MB in-browser decode limit, so "
                "only its header was read. Download the original for "
                "full-resolution viewing."
            )
        return payload

    raw, truncated = _fetch_bytes(url, MAX_TIFF_INLINE_BYTES)
    payload = _parse_tiff_bytes(raw, truncated)
    if truncated:
        payload["file_bytes"] = size
    return payload


def _remote_file_size(url: str) -> Optional[int]:
    """Return the remote size when Range requests are honoured, else ``None``.

    The probe is format-agnostic: ZIP uses it to read its central directory, TAR
    to decide whether the archive fits the inspection budget before streaming it,
    and TIFF to avoid pulling a multi-gigabyte raster just for its header.
    """
    try:
        head = HTTP_SESSION.head(
            url,
            headers=_file_headers(),
            allow_redirects=True,
            timeout=(PROBE_TIMEOUT, HEAD_TIMEOUT),
        )
        length = head.headers.get("Content-Length") or ""
        accepts = "bytes" in (head.headers.get("Accept-Ranges") or "").casefold()
        if accepts and length.isdigit():
            return int(length)
    except requests.RequestException:
        pass

    # Zenodo's CDN omits ``Accept-Ranges`` on HEAD and answers it slowly, so a
    # one-byte Range GET is the authoritative (and fast) capability probe.
    try:
        probe = _session_get(
            url,
            headers=_file_headers({"Range": "bytes=0-0"}),
            stream=True,
            timeout=(PROBE_TIMEOUT, PREVIEW_TIMEOUT),
        )
        try:
            if probe.status_code != 206:
                return None
            match = _RANGE_TOTAL_RE.match(probe.headers.get("Content-Range") or "")
            return int(match.group(1)) if match else None
        finally:
            probe.close()
    except requests.RequestException:
        return None


def _archive_entry(name: str, size: int) -> Dict[str, Any]:
    """One listing row of a ZIP or TAR archive.

    ``previewable`` is resolved server-side from the same registry the viewer
    publishes, so the payload is self-describing: the UI can mark (and grey out)
    rows without duplicating the extension table.
    """
    kind, _limit = resolve_preview_spec(name)
    return {
        "name": name,
        "size": int(size),
        "size_human": human_size(int(size)),
        "ext": file_extension(name),
        "previewable": kind not in ("unsupported", "zip", "tar", "video"),
    }


def _preview_zip(url: str) -> Dict[str, Any]:
    """List up to 200 entries of a remote ZIP, reading only its directory."""
    size = _remote_file_size(url)
    if not size:
        return {"kind": "unsupported", "reason": NO_RANGE_REASON}
    try:
        with zipfile.ZipFile(_HttpRangeFile(url, size)) as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        logger.info("ZIP preview failed for %s: %s", url, exc)
        return {"kind": "unsupported", "reason": BAD_ZIP_REASON}

    entries = [
        _archive_entry(info.filename, int(info.file_size))
        for info in infos[:MAX_ZIP_ENTRIES]
    ]
    return {
        "kind": "zip",
        "archive_format": "zip",
        "entry_count": len(infos),
        "entries": entries,
    }


def _validate_member_path(inner: Any) -> str:
    """Reject a member path that would escape its archive (``..``, absolute)."""
    path = str(inner or "").strip().replace("\\", "/")
    if not path:
        raise PreviewError("missing 'inner' parameter")
    segments = path.split("/")
    if path.startswith("/") or any(
        segment in ("..", "") for segment in segments[:-1]
    ):
        raise PreviewError("Archive entry path escapes the archive.", 400)
    if segments[-1] == ".." or re.match(r"^[A-Za-z]:", path):
        raise PreviewError("Archive entry path escapes the archive.", 400)
    return path


def _oversized_archive_reason(size: Optional[int]) -> str:
    """Notice for a TAR archive beyond the inspection budget."""
    limit_mb = MAX_TAR_BYTES // 1048576
    if size:
        return (
            f"TAR archive is {human_size(size)} — beyond the {limit_mb} MB "
            "inspection limit. Download the original to inspect it locally."
        )
    return (
        f"TAR archive exceeds the {limit_mb} MB inspection limit. "
        "Download the original to inspect it locally."
    )


def _tar_members(raw: bytes) -> List[tarfile.TarInfo]:
    """Regular-file members of an in-memory TAR (plain, gzip, bzip2 or xz)."""
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as archive:
        return [info for info in archive.getmembers() if info.isfile()]


def _tar_prefix_members(raw: bytes) -> List[tarfile.TarInfo]:
    """Regular-file headers recoverable from the prefix of a huge TAR.

    ``getmembers()`` raises on EOF and throws away everything it already parsed,
    so the archive is walked member by member instead: the sequential streaming
    mode (``r|*``) hands out each header as soon as it has been read, and a
    truncated stream stops the loop while keeping every entry collected so far.
    """
    members: List[tarfile.TarInfo] = []
    try:
        archive = tarfile.open(fileobj=io.BytesIO(raw), mode="r|*")
    except (
        tarfile.TarError,
        EOFError,
        OSError,
        zlib.error,
        lzma.LZMAError,
    ) as exc:
        logger.info("TAR prefix scan failed: %s", exc)
        return members
    try:
        while len(members) < MAX_ZIP_ENTRIES:
            member = archive.next()
            if member is None:
                break
            if member.isfile():
                members.append(member)
    except (
        tarfile.TarError,
        EOFError,
        OSError,
        zlib.error,
        lzma.LZMAError,
    ) as exc:
        logger.info("TAR prefix scan kept %d entr(ies): %s", len(members), exc)
    finally:
        archive.close()
    return members


def _oversized_tar_payload(
    raw: bytes, size: Optional[int], archive_format: str
) -> Dict[str, Any]:
    """Partial listing built from the leading prefix of an oversized TAR.

    TAR has no central directory, so a multi-gigabyte archive cannot be listed
    remotely — but the headers of its first members travel in the first
    :data:`TAR_PARTIAL_PREFIX_BYTES` bytes. The streaming scan recovers what it
    can and flags ``partial_listing``; every entry stays non-previewable because
    extracting a member needs the whole stream. A prefix that yields nothing
    (solid ``.tar.xz``, damaged file) degrades to the plain oversize notice.
    """
    members = _tar_prefix_members(raw)
    if not members:
        return {
            "kind": "unsupported",
            "reason": _oversized_archive_reason(size),
            "archive_bytes": size,
        }
    entries = [_archive_entry(info.name, int(info.size)) for info in members]
    for entry in entries:
        entry["previewable"] = False
    return {
        "kind": "zip",
        "archive_format": archive_format,
        "entry_count": len(members),
        "entries": entries,
        "partial_listing": True,
        # A failed HEAD probe still bounds the archive from below by the budget
        # the read was cut at, so the banner can always name a size.
        "archive_bytes": size or MAX_TAR_BYTES,
        "prefix_bytes": len(raw),
    }


def _preview_tar(url: str, filename: str) -> Dict[str, Any]:
    """List a remote TAR archive under the 25 MB inspection budget.

    Unlike ZIP there is no central directory to range-read: the archive is
    streamed once and expanded from memory (never written to disk), which is why
    a 25 MB ceiling exists. The payload is the ZIP listing payload — same
    ``kind``, same rows, same member preview — so the overlay renders it with the
    very same table, filter and breadcrumb. Above that budget only the first
    :data:`TAR_PARTIAL_PREFIX_BYTES` are read, which still recovers the leading
    member headers (:func:`_oversized_tar_payload`).
    """
    size = _remote_file_size(url)
    archive_format = file_extension(filename).lstrip(".") or "tar"
    if size and size > MAX_TAR_BYTES:
        raw, _truncated = _fetch_bytes(url, TAR_PARTIAL_PREFIX_BYTES)
        return _oversized_tar_payload(raw, size, archive_format)
    raw, truncated = _fetch_bytes(url, MAX_TAR_BYTES)
    if truncated:
        # The 25 MB buffer is already in memory: scanning it costs no request.
        return _oversized_tar_payload(raw, size, archive_format)
    try:
        members = _tar_members(raw)
    except (tarfile.TarError, OSError, EOFError) as exc:
        logger.info("TAR preview failed for %s: %s", url, exc)
        return {"kind": "unsupported", "reason": BAD_TAR_REASON}
    return {
        "kind": "zip",
        "archive_format": archive_format,
        "entry_count": len(members),
        "entries": [
            _archive_entry(info.name, int(info.size))
            for info in members[:MAX_ZIP_ENTRIES]
        ],
    }


def _read_tar_member(raw: bytes, member_path: str, limit: int) -> bytes:
    """Bytes of one TAR member, capped at ``limit + 1`` to detect truncation."""
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as archive:
            member = archive.getmember(member_path)
            if not member.isfile():
                raise PreviewError("Archive entry not found or is a directory.", 404)
            if member.size > MAX_ZIP_MEMBER_BYTES:
                raise PreviewError(
                    "File inside archive is too large to preview in the browser.",
                    413,
                )
            handle = archive.extractfile(member)
            return handle.read(limit + 1) if handle else b""
    except KeyError as exc:
        raise PreviewError(
            "Archive entry not found or is a directory.", 404
        ) from exc


def _member_unsupported_reason(kind: str, name: str) -> str:
    """Reason for a member that is never opened from inside another archive."""
    if kind == "video":
        return INNER_VIDEO_REASON
    if kind in ("zip", "tar"):
        return ARCHIVE_UNSUPPORTED_REASON
    return _unsupported_reason(name)


def _preview_tar_member(url: str, inner: str) -> Dict[str, Any]:
    """Render one file stored inside a remote TAR archive."""
    member_path = _validate_member_path(inner)
    kind, limit = resolve_preview_spec(member_path)
    if kind in ("unsupported", "zip", "tar", "video"):
        return {
            "kind": "unsupported",
            "reason": _member_unsupported_reason(kind, member_path),
            "inner_path": member_path,
        }

    size = _remote_file_size(url)
    if size and size > MAX_TAR_BYTES:
        return {
            "kind": "unsupported",
            "reason": _oversized_archive_reason(size),
            "inner_path": member_path,
            "archive_bytes": size,
        }
    raw, truncated = _fetch_bytes(url, MAX_TAR_BYTES)
    if truncated:
        return {
            "kind": "unsupported",
            "reason": _oversized_archive_reason(size),
            "inner_path": member_path,
        }
    try:
        member_raw = _read_tar_member(raw, member_path, limit)
    except (tarfile.TarError, OSError, EOFError) as exc:
        logger.info("TAR member preview failed for %s (%s): %s", url, inner, exc)
        return {
            "kind": "unsupported",
            "reason": BAD_TAR_REASON,
            "inner_path": member_path,
        }

    payload = _render_member_payload(
        kind, member_raw[:limit], len(member_raw) > limit, limit, member_path
    )
    payload["inner_path"] = member_path
    return payload


def _render_member_payload(
    kind: str, raw: bytes, truncated: bool, limit: int, inner: str
) -> Dict[str, Any]:
    """Render one archive member's bytes exactly like a direct download would.

    ZIP and TAR members share this tail: images and PDFs are base64-inlined (an
    inner URL cannot be hot-linked), everything else goes through the same
    registry parser as a standalone file.
    """
    if kind == "image":
        if truncated:
            return {
                "kind": "unsupported",
                "reason": "Image inside archive is too large to preview.",
            }
        mime = IMAGE_MIME_TYPES.get(file_extension(inner), "application/octet-stream")
        return {
            "kind": "image",
            "image_url": f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}",
            "from_zip": True,
        }
    if kind == "pdf":
        if truncated:
            return {
                "kind": "unsupported",
                "reason": "PDF inside archive is too large to preview.",
            }
        return {
            "kind": "pdf",
            "pdf_base64": base64.b64encode(raw).decode("ascii"),
            "from_zip": True,
        }
    return _build_preview_payload(_render_bytes(kind, raw, truncated, inner), limit)


def _preview_zip_member(url: str, inner: str) -> Dict[str, Any]:
    """Render one file stored inside a remote ZIP, reading only that member.

    The central directory is reached through ``_HttpRangeFile``; only the member's
    own compressed bytes travel over the wire, under the same registry budgets as
    a direct download. Unsupported extensions never open the archive.
    """
    if inner.endswith("/"):
        raise PreviewError("Archive entry not found or is a directory.", 404)
    kind, limit = resolve_preview_spec(inner)
    if kind in ("unsupported", "zip", "tar", "video"):
        return {
            "kind": "unsupported",
            "reason": _member_unsupported_reason(kind, inner),
            "inner_path": inner,
        }

    size = _remote_file_size(url)
    if not size:
        return {
            "kind": "unsupported",
            "reason": NO_RANGE_REASON,
            "inner_path": inner,
        }
    try:
        with zipfile.ZipFile(_HttpRangeFile(url, size)) as archive:
            info = archive.getinfo(inner)
            if info.is_dir():
                raise PreviewError(
                    "Archive entry not found or is a directory.", 404
                )
            if (
                info.file_size > MAX_ZIP_MEMBER_BYTES
                or info.compress_size > MAX_ZIP_BYTES
            ):
                raise PreviewError(
                    "File inside archive is too large to preview in the browser.",
                    413,
                )
            with archive.open(info) as handle:
                raw = handle.read(limit + 1)
    except KeyError as exc:
        raise PreviewError(
            "Archive entry not found or is a directory.", 404
        ) from exc
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        logger.info("ZIP member preview failed for %s (%s): %s", url, inner, exc)
        return {
            "kind": "unsupported",
            "reason": BAD_ZIP_REASON,
            "inner_path": inner,
        }

    payload = _render_member_payload(
        kind, raw[:limit], len(raw) > limit, limit, inner
    )
    payload["inner_path"] = inner
    return payload


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def build_preview(url: Any, name: Any = "", inner: Any = "") -> Dict[str, Any]:
    """Classify one remote file through ``PREVIEW_REGISTRY`` and preview it.

    ``inner`` names a file stored inside an archive: the archive URL is the one
    validated against the allow-list, and only that member is read. ZIP archives
    use HTTP range requests, TAR archives are streamed once under a 25 MB budget.
    """
    target = validate_preview_url(url)
    filename = str(name or "").strip() or urlsplit(target).path.rsplit("/", 1)[-1]
    inner_path = str(inner or "").strip()
    if inner_path:
        logger.debug("Preview member %s of %s", inner_path, filename)
        if resolve_preview_spec(filename)[0] == "tar":
            return _preview_tar_member(target, inner_path)
        return _preview_zip_member(target, inner_path)

    kind, limit = resolve_preview_spec(filename)
    logger.debug("Preview %s (%s)", filename, kind)

    if kind in ("table", "xlsx", "notebook", "structured", "text"):
        return _preview_bytes(target, kind, limit, filename)
    if kind == "zip":
        return _preview_zip(target)
    if kind == "tar":
        return _preview_tar(target, filename)
    if kind == "image":
        return {"kind": "image", "image_url": target}
    if kind == "tiff":
        return _preview_tiff(target)
    if kind == "video":
        # Hot-linked: the browser streams the payload from the repository host,
        # so no backend byte budget applies to a multi-gigabyte video.
        return {
            "kind": "video",
            "video_url": target,
            "mime": VIDEO_MIME_TYPES.get(file_extension(filename), "video/mp4"),
        }
    if kind == "pdf":
        return _preview_pdf(target)
    return {"kind": "unsupported", "reason": _unsupported_reason(filename)}




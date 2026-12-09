"""Bounded, read-only preview of remote record files.

The dashboard lets a researcher glance at a CSV, a PDF, source code or the table
of contents of a multi-gigabyte ZIP without downloading the record. This module
therefore never reads more than a hard byte budget per format, and inspects
remote ZIP archives through HTTP ``Range`` requests so that only the central
directory travels over the wire. A file stored inside such an archive can be
previewed on its own (``inner`` argument): only that member's bytes are read.

``PREVIEW_REGISTRY`` is the single declarative table mapping every previewable
extension (or exact basename such as ``Makefile``) to a handler kind and its
byte budget, and direct URLs and ZIP members both render through the same
byte parsers. Spreadsheets (``.xlsx``) and Jupyter notebooks (``.ipynb``) are
parsed with the standard library only — ``zipfile`` plus ``xml.etree`` for the
former, ``json`` for the latter — so a tabular file always reaches the same
Table/Profile/Chart views whatever its container.

Security: only ``https://`` URLs on ``zenodo.org`` or ``infoscience.epfl.ch``
are accepted (SSRF allow-list), and every fetch is bounded.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import logging
import math
import re
import xml.etree.ElementTree as ET
import zipfile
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

IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}

#: Source code, configuration and documentation all share the text viewer.
_TEXT_EXTENSIONS = (
    ".txt", ".md", ".rst", ".tex", ".bib",
    ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".xml",
    ".py", ".sh", ".bash", ".zsh", ".js", ".ts", ".jsx", ".tsx", ".vue",
    ".c", ".cpp", ".h", ".hpp", ".rs", ".go", ".java",
    ".r", ".jl", ".m", ".sql",
    ".gitignore", ".env.example",
)

#: Single source of truth for previewable formats: normalized extension (or
#: exact lower-case basename) -> ``(handler_kind, byte_limit)``.
PREVIEW_REGISTRY: Dict[str, Tuple[str, int]] = {
    ".csv": ("table", TABULAR_BYTE_LIMIT),
    ".tsv": ("table", TABULAR_BYTE_LIMIT),
    ".xlsx": ("xlsx", MAX_INNER_XLSX_BYTES),
    ".json": ("structured", STRUCTURED_BYTE_LIMIT),
    ".geojson": ("structured", STRUCTURED_BYTE_LIMIT),
    ".ipynb": ("notebook", STRUCTURED_BYTE_LIMIT),
    ".zip": ("zip", 0),
    ".pdf": ("pdf", MAX_INNER_PDF_BYTES),
    # Extensionless files every repository and code archive contains.
    "makefile": ("text", TEXT_BYTE_LIMIT),
    "dockerfile": ("text", TEXT_BYTE_LIMIT),
    "license": ("text", TEXT_BYTE_LIMIT),
    "readme": ("text", TEXT_BYTE_LIMIT),
    **{ext: ("image", MAX_INNER_IMAGE_BYTES) for ext in IMAGE_MIME_TYPES},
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

#: Transient failures of a pooled keep-alive socket: the CDN closes it while
#: idle (connect/read error) or hands out a socket that is already dead.
#: ``raise_on_status=False`` keeps real HTTP errors visible to the callers
#: instead of burning the retry budget on them.
RETRY_POLICY = Retry(
    total=2,
    connect=2,
    read=1,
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
#: Archives that are not ZIP cannot be inspected in the browser at all; the
#: generic "binary scientific format" wording would be misleading for them.
_ARCHIVE_EXTENSIONS = (
    ".zip", ".tar.gz", ".tgz", ".tar", ".rar", ".7z", ".bz2", ".xz",
)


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
    """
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
            buffer = bytearray()
            for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                if not chunk:
                    continue
                buffer.extend(chunk)
                if len(buffer) > limit:
                    del buffer[limit:]
                    return bytes(buffer), True
            return bytes(buffer), False
        finally:
            response.close()
    except requests.RequestException as exc:
        raise PreviewError(f"cannot fetch remote file: {exc}", 502) from exc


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


def _parse_structured_bytes(
    raw: bytes, truncated: bool, ext: str = ""
) -> Dict[str, Any]:
    """JSON/GeoJSON from a bounded buffer; unparsable input degrades to text.

    A ``.geojson`` cut at the byte budget can never be valid JSON, so the
    fallback is flagged with ``geojson_truncated``: the viewer then explains that
    the map preview limit — not the file — is what hides the geometry.
    """
    text = _decode(raw)
    try:
        parsed = json.loads(text)
    except ValueError:
        fallback: Dict[str, Any] = {
            "kind": "text",
            "truncated": truncated,
            "content": text,
        }
        if truncated and str(ext).casefold() == ".geojson":
            fallback["geojson_truncated"] = True
        return fallback
    if isinstance(parsed, dict) and parsed.get("type") in GEOJSON_TYPES:
        return {"kind": "geojson", "geojson": parsed}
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
    return _parse_text_bytes(raw, truncated)


def _build_preview_payload(payload: Dict[str, Any], limit: int) -> Dict[str, Any]:
    """Attach the byte budget to a payload the byte limit actually cut.

    The viewer derives its truncation banner from ``byte_limit`` instead of
    hardcoding "256 KB", so a text file (256 KB) and a GeoJSON document (1 MB)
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


_RANGE_TOTAL_RE = re.compile(r"bytes\s+\d+-\d+/(\d+)", re.IGNORECASE)


def _remote_zip_size(url: str) -> Optional[int]:
    """Return the remote size when Range requests are honoured, else ``None``."""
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


def _preview_zip(url: str) -> Dict[str, Any]:
    """List up to 200 entries of a remote ZIP, reading only its directory."""
    size = _remote_zip_size(url)
    if not size:
        return {"kind": "unsupported", "reason": NO_RANGE_REASON}
    try:
        with zipfile.ZipFile(_HttpRangeFile(url, size)) as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        logger.info("ZIP preview failed for %s: %s", url, exc)
        return {"kind": "unsupported", "reason": BAD_ZIP_REASON}

    entries = [
        {
            "name": info.filename,
            "size": int(info.file_size),
            "size_human": human_size(int(info.file_size)),
            "ext": file_extension(info.filename),
        }
        for info in infos[:MAX_ZIP_ENTRIES]
    ]
    return {"kind": "zip", "entry_count": len(infos), "entries": entries}


def _preview_zip_member(url: str, inner: str) -> Dict[str, Any]:
    """Render one file stored inside a remote ZIP, reading only that member.

    The central directory is reached through ``_HttpRangeFile``; only the member's
    own compressed bytes travel over the wire, under the same registry budgets as
    a direct download. Unsupported extensions never open the archive.
    """
    if inner.endswith("/"):
        raise PreviewError("Archive entry not found or is a directory.", 404)
    kind, limit = resolve_preview_spec(inner)
    if kind in ("unsupported", "zip"):
        return {
            "kind": "unsupported",
            "reason": _unsupported_reason(inner),
            "inner_path": inner,
        }

    size = _remote_zip_size(url)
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

    truncated = len(raw) > limit
    raw = raw[:limit]
    if kind == "image":
        if truncated:
            return {
                "kind": "unsupported",
                "reason": "Image inside archive is too large to preview.",
                "inner_path": inner,
            }
        mime = IMAGE_MIME_TYPES.get(file_extension(inner), "application/octet-stream")
        payload: Dict[str, Any] = {
            "kind": "image",
            "image_url": f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}",
            "from_zip": True,
        }
    elif kind == "pdf":
        if truncated:
            return {
                "kind": "unsupported",
                "reason": "PDF inside archive is too large to preview.",
                "inner_path": inner,
            }
        payload = {
            "kind": "pdf",
            "pdf_base64": base64.b64encode(raw).decode("ascii"),
            "from_zip": True,
        }
    else:
        payload = _build_preview_payload(
            _render_bytes(kind, raw, truncated, inner), limit
        )
    payload["inner_path"] = inner
    return payload


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def build_preview(url: Any, name: Any = "", inner: Any = "") -> Dict[str, Any]:
    """Classify one remote file through ``PREVIEW_REGISTRY`` and preview it.

    ``inner`` names a file stored inside a ``.zip`` archive: the archive URL is
    the one validated against the allow-list, and only that member is read.
    """
    target = validate_preview_url(url)
    filename = str(name or "").strip() or urlsplit(target).path.rsplit("/", 1)[-1]
    inner_path = str(inner or "").strip()
    if inner_path:
        logger.debug("Preview member %s of %s", inner_path, filename)
        return _preview_zip_member(target, inner_path)

    kind, limit = resolve_preview_spec(filename)
    logger.debug("Preview %s (%s)", filename, kind)

    if kind in ("table", "xlsx", "notebook", "structured", "text"):
        return _preview_bytes(target, kind, limit, filename)
    if kind == "zip":
        return _preview_zip(target)
    if kind == "image":
        return {"kind": "image", "image_url": target}
    if kind == "pdf":
        return _preview_pdf(target)
    return {"kind": "unsupported", "reason": _unsupported_reason(filename)}




"""Cross-platform developer tasks mirroring the Makefile targets.

``make`` is not available in every Windows shell, so each target also runs as
``python tasks.py <target>`` with only the standard library:

    run      start the dashboard on http://127.0.0.1:8080/
    test     run the full regression suite
    check    compile Python, syntax-check both JS files, then run the tests
    harvest  run a seven-day dataset harvest
    build    package the zero-install desktop app into dist/ENAC-IT4R-Harvester-<os>.zip
    clean    remove __pycache__ directories and stray .pyc files
"""

from __future__ import annotations

import argparse
import os
import shutil
import struct
import subprocess
import sys
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PYTHON_SOURCES = ("backend", "run.py", "tests", "tasks.py")
JS_FILES = ("frontend/preview.js", "frontend/app.js")
#: Never descend into environments or VCS folders while cleaning byte-code.
SKIP_DIRS = frozenset({".git", ".venv", "venv", "env", "node_modules"})

#: PyInstaller recipe shared by the local build task and the CI workflow.
DESKTOP_SPEC = "ENAC-IT4R-Harvester.spec"
DIST_DIR = ROOT / "dist"
#: Artefacts are collected here before zipping; ``build/`` is git-ignored.
PACKAGE_STAGING = ROOT / "build" / "desktop-package"
#: Generated application icons read by ``DESKTOP_SPEC`` (git-ignored as well).
ICON_DIR = ROOT / "build" / "icons"

#: Windows icon entries (PNG-compressed, Vista+ layout), largest first.
ICO_SIZES = (256, 64, 32, 16)
#: Apple ICNS chunks: ``ic08`` is 256x256, ``ic07`` is 128x128.
ICNS_CHUNKS = (("ic08", 256), ("ic07", 128))
#: EPFL crimson badge and its white data-node mark.
BRAND_RED = (255, 0, 0)


def _png(size: int, rows: list) -> bytes:
    """Encode RGBA scanlines as a PNG file (filter 0, one IDAT chunk)."""

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    raw = b"".join(b"\x00" + row for row in rows)
    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def _inside_rounded_rect(
    x: float,
    y: float,
    left: float,
    top: float,
    right: float,
    bottom: float,
    radius: float,
) -> bool:
    """Point-in-rounded-rectangle test in normalised (0..1) coordinates."""
    if x < left or x > right or y < top or y > bottom:
        return False
    cx = min(max(x, left + radius), right - radius)
    cy = min(max(y, top + radius), bottom - radius)
    return (x - cx) ** 2 + (y - cy) ** 2 <= radius * radius


def _mark_shapes(size: int) -> list:
    """Geometry of the white data-node mark, normalised to the 0..1 square.

    Three columns read as a data grid on every launcher size; two columns keep
    the cells at least two pixels wide on the 16 px favicon, where a 3x3 grid
    would blur into a single blob.
    """
    columns = 3 if size >= 32 else 2
    span = 0.48 if columns == 3 else 0.46
    gap = 0.045 if columns == 3 else 0.12
    cell = (span - gap * (columns - 1)) / columns
    start = (1.0 - span) / 2.0
    shapes = []
    for row in range(columns):
        for column in range(columns):
            if columns == 3 and row == 1 and column == 1:
                continue  # the centre slot is the node drawn below
            left = start + column * (cell + gap)
            top = start + row * (cell + gap)
            shapes.append(("rect", left, top, left + cell, top + cell, cell * 0.18))
    if columns == 3:
        shapes.append(("circle", 0.5, 0.5, cell * 0.62))
    return shapes


def _in_mark(x: float, y: float, shapes: list) -> bool:
    """True when the point falls inside any data-node mark shape."""
    for shape in shapes:
        if shape[0] == "rect":
            _, left, top, right, bottom, radius = shape
            if _inside_rounded_rect(x, y, left, top, right, bottom, radius):
                return True
        else:
            _, cx, cy, radius = shape
            if (x - cx) ** 2 + (y - cy) ** 2 <= radius * radius:
                return True
    return False


def _render_icon(size: int) -> list:
    """RGBA scanlines of one icon: crimson badge, white mark, anti-aliased."""
    supersample = 3 if size <= 64 else 2
    samples = supersample * supersample
    shapes = _mark_shapes(size)
    margin = 0.045
    radius = 0.235
    rows = []
    for y in range(size):
        row = bytearray()
        for x in range(size):
            badge = 0
            mark = 0
            for sub_y in range(supersample):
                fy = (y + (sub_y + 0.5) / supersample) / size
                for sub_x in range(supersample):
                    fx = (x + (sub_x + 0.5) / supersample) / size
                    if not _inside_rounded_rect(
                        fx, fy, margin, margin, 1.0 - margin, 1.0 - margin, radius
                    ):
                        continue
                    badge += 1
                    if _in_mark(fx, fy, shapes):
                        mark += 1
            if not badge:
                row += b"\x00\x00\x00\x00"
                continue
            white = mark / badge
            # Red and white share the same red channel (255): only G/B move.
            row += bytes(
                (
                    BRAND_RED[0],
                    round(255 * white),
                    round(255 * white),
                    round(255 * badge / samples),
                )
            )
        rows.append(bytes(row))
    return rows


def _ico(images: list) -> bytes:
    """Multi-size PNG-in-ICO container: header, one entry per size, then data."""
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = b""
    body = b""
    for size, png in images:
        # A zero width/height byte means 256 pixels in the ICO format.
        dimension = 0 if size >= 256 else size
        entries += struct.pack(
            "<BBBBHHII", dimension, dimension, 0, 0, 1, 32, len(png), offset
        )
        body += png
        offset += len(png)
    return header + entries + body


def _icns(chunks: list) -> bytes:
    """Apple ICNS container: magic, total length, then length-prefixed chunks."""
    payload = b"".join(
        tag.encode("ascii") + struct.pack(">I", len(png) + 8) + png
        for tag, png in chunks
    )
    return b"icns" + struct.pack(">I", len(payload) + 8) + payload


def generate_app_icons(target_dir=None) -> tuple:
    """Write ``app_icon.ico`` and ``app_icon.icns``, returning both paths.

    Produced with ``struct`` and ``zlib`` alone: PyInstaller only needs the
    finished files, so the build stays free of Pillow or any other image
    dependency (``requirements-build.txt`` remains PyInstaller only).
    """
    directory = Path(target_dir) if target_dir else ICON_DIR
    directory.mkdir(parents=True, exist_ok=True)

    sizes = sorted({*ICO_SIZES, *(size for _, size in ICNS_CHUNKS)}, reverse=True)
    png_cache = {size: _png(size, _render_icon(size)) for size in sizes}

    ico_path = directory / "app_icon.ico"
    ico_path.write_bytes(_ico([(size, png_cache[size]) for size in ICO_SIZES]))

    icns_path = directory / "app_icon.icns"
    icns_path.write_bytes(_icns([(tag, png_cache[size]) for tag, size in ICNS_CHUNKS]))

    for path in (ico_path, icns_path):
        try:
            shown = path.relative_to(ROOT)
        except ValueError:  # a custom target folder (tests)
            shown = path
        print(f"Icon written: {shown} ({path.stat().st_size} bytes)")
    return ico_path, icns_path


def _run(*command: str) -> None:
    """Run one command from the repository root, failing the task on error."""
    print("$ " + " ".join(command), flush=True)
    try:
        subprocess.run(command, cwd=ROOT, check=True)
    except FileNotFoundError as exc:
        raise SystemExit(f"command not found: {command[0]} ({exc})") from exc
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode) from None


def task_run() -> None:
    """Start the dashboard."""
    _run(sys.executable, "run.py")


def task_test() -> None:
    """Run the full regression suite."""
    _run(sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v")


def task_check() -> None:
    """Compile Python, syntax-check the frontend, then run the tests."""
    _run(sys.executable, "-m", "compileall", "-q", *PYTHON_SOURCES)
    for js_file in JS_FILES:
        _run("node", "--check", js_file)
    task_test()


def task_harvest() -> None:
    """Run a seven-day dataset harvest."""
    _run(
        sys.executable, "run.py", "--harvest", "--days", "7", "--type", "dataset"
    )


def task_clean() -> None:
    """Delete byte-code caches only; no tracked file is ever touched."""
    removed = 0
    for current, dirs, files in os.walk(ROOT):
        dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
        if "__pycache__" in dirs:
            shutil.rmtree(Path(current) / "__pycache__", ignore_errors=True)
            dirs.remove("__pycache__")
            removed += 1
        for name in files:
            if name.endswith(".pyc"):
                (Path(current) / name).unlink(missing_ok=True)
    print(f"Removed {removed} __pycache__ director{'y' if removed == 1 else 'ies'}.")


def desktop_platform_tag() -> str:
    """Suffix of the published archive: ``windows``, ``macos`` or the OS name."""
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return sys.platform


def desktop_archive_path() -> Path:
    """``dist/ENAC-IT4R-Harvester-<os>.zip``, the artefact CI uploads."""
    return DIST_DIR / f"ENAC-IT4R-Harvester-{desktop_platform_tag()}.zip"


def _seed_demo_data(staging: Path) -> None:
    """Ship ``data/`` next to the executable for an instant offline demo.

    The desktop build prefers a ``data/`` folder beside the binary
    (``backend.config.data_dir``), so a pre-seeded ``harvester.db`` makes the
    unzipped folder open with records already in place - no harvest needed.
    """
    database = ROOT / "data" / "harvester.db"
    if not database.is_file():
        print("--seed-data: data/harvester.db not found, nothing copied.")
        return
    target = staging / "data"
    shutil.copytree(
        ROOT / "data", target, ignore=shutil.ignore_patterns("__pycache__")
    )
    print(f"Seeded {target.relative_to(ROOT)} (portable mode: shipped with the app).")


def _stage_desktop_bundle(seed_data: bool) -> Path:
    """Copy the build output into one folder that mirrors the archive content."""
    staging = PACKAGE_STAGING / desktop_archive_path().stem
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    if os.name == "nt":
        executable = DIST_DIR / "ENAC-IT4R-Harvester.exe"
        if not executable.is_file():
            raise SystemExit(f"missing build output: {executable}")
        shutil.copy2(executable, staging / executable.name)
        if seed_data:
            _seed_demo_data(staging)
        return staging

    bundle = DIST_DIR / "ENAC-IT4R-Harvester.app"
    if not bundle.is_dir():
        raise SystemExit(f"missing build output: {bundle}")
    shutil.copytree(bundle, staging / bundle.name, symlinks=True)
    if seed_data:
        print(
            "--seed-data only applies to the Windows portable build: on macOS the "
            "app keeps its state in ~/.enac-it4r-harvester/data."
        )
    return staging


def _zip_directory(source: Path, target: Path) -> None:
    """Zip the *contents* of ``source`` so the archive unpacks ready to run."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(source).as_posix())
    megabytes = target.stat().st_size / (1024 * 1024)
    print(f"Packaged {target.relative_to(ROOT)} ({megabytes:.1f} MB)")


def task_build(seed_data: bool = False) -> None:
    """Build the zero-install desktop app and zip it into ``dist/``."""
    try:
        import PyInstaller  # noqa: F401 - build-only dependency
    except ImportError:
        raise SystemExit(
            "PyInstaller is not installed. Install the build requirements first:\n"
            "    pip install -r requirements-build.txt"
        ) from None

    generate_app_icons()
    _run(sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", DESKTOP_SPEC)
    staging = _stage_desktop_bundle(seed_data)
    _zip_directory(staging, desktop_archive_path())
    shutil.rmtree(staging, ignore_errors=True)


TASKS = {
    "run": task_run,
    "test": task_test,
    "check": task_check,
    "harvest": task_harvest,
    "build": task_build,
    "clean": task_clean,
}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("task", choices=sorted(TASKS))
    parser.add_argument(
        "--seed-data",
        action="store_true",
        help="with 'build': ship data/harvester.db next to the Windows executable",
    )
    args = parser.parse_args(argv)
    if args.seed_data and args.task != "build":
        parser.error("--seed-data is only valid with the 'build' task")
    if args.task == "build":
        task_build(seed_data=args.seed_data)
    else:
        TASKS[args.task]()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

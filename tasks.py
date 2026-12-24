"""Cross-platform developer tasks mirroring the Makefile targets.

``make`` is not available in every Windows shell, so each target also runs as
``python tasks.py <target>`` with only the standard library:

    run      start the dashboard on http://127.0.0.1:8080/
    test     run the full regression suite
    check    compile Python, syntax-check every frontend JS file, then run the tests
    harvest  run a seven-day dataset harvest
    audit    read-only: stored-row partition and Zenodo/Infoscience overlap audit
    orgunits refresh the local Infoscience OrgUnit registry snapshot
    build    package the zero-install desktop app into dist/ENAC-IT4R-Harvester-<os>.zip
    clean    remove __pycache__ directories and stray .pyc files
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PYTHON_SOURCES = ("backend", "run.py", "tests", "tasks.py")
JS_FILES = ("frontend/glossary.js", "frontend/preview.js", "frontend/app.js")
#: Never descend into environments or VCS folders while cleaning byte-code.
SKIP_DIRS = frozenset({".git", ".venv", "venv", "env", "node_modules"})

#: PyInstaller recipe shared by the local build task and the CI workflow.
DESKTOP_SPEC = "ENAC-IT4R-Harvester.spec"
DIST_DIR = ROOT / "dist"
#: Artefacts are collected here before zipping; ``build/`` is git-ignored.
PACKAGE_STAGING = ROOT / "build" / "desktop-package"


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


def task_audit() -> None:
    """Print the stored-row partition and the Zenodo/Infoscience overlap audit."""
    _run(sys.executable, "run.py", "--audit")


def task_orgunits() -> None:
    """Refresh the local OrgUnit registry snapshot and print its diff."""
    _run(sys.executable, "run.py", "--orgunits")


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
    if importlib.util.find_spec("PyInstaller") is None:
        raise SystemExit(
            "PyInstaller is not installed. Install the build requirements first:\n"
            "    pip install -r requirements-build.txt"
        )

    _run(sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", DESKTOP_SPEC)
    staging = _stage_desktop_bundle(seed_data)
    _zip_directory(staging, desktop_archive_path())
    shutil.rmtree(staging, ignore_errors=True)


TASKS = {
    "run": task_run,
    "test": task_test,
    "check": task_check,
    "harvest": task_harvest,
    "audit": task_audit,
    "orgunits": task_orgunits,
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

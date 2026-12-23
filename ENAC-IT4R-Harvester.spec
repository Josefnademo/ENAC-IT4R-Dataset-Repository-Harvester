# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller recipe for the zero-install ENAC-IT4R Harvester desktop build.

    pip install -r requirements-build.txt
    python tasks.py build          # -> dist/ENAC-IT4R-Harvester-<os>.zip

Windows gets a single clickable ``ENAC-IT4R-Harvester.exe``; macOS additionally
gets a double-clickable ``ENAC-IT4R-Harvester.app`` wrapping the same one-file
binary. ``console=True`` is deliberate: the terminal window streams the live
harvest/server logs and closing it stops the local server.

``frontend/`` is bundled as data and read at runtime through ``sys._MEIPASS``
(``backend.config.bundle_dir``); SQLite and the JSON mirror are written outside
the bundle (``backend.config.data_dir``), so records survive restarts. Windows
embeds ``assets/icon.ico`` and macOS ``assets/icon.icns``: the committed,
pre-built EPFL-crimson artwork (multi-size PNG-in-ICO, ICNS with ``ic08`` and
``ic07`` chunks).
"""

import runpy
import sys
from pathlib import Path

#: Injected by PyInstaller; the cwd fallback only helps spec-aware editors.
ROOT = Path(globals().get("SPECPATH") or Path.cwd()).resolve()

#: Read once from the single source of truth without importing the package:
#: ``runpy`` behaves exactly like an import but needs no ``sys.path`` setup, so
#: the recipe needs no lint suppression at all.
APP_VERSION = runpy.run_path(str(ROOT / "backend" / "config.py"))["APP_VERSION"]

sys.path.insert(0, str(ROOT))

#: Standard-library modules imported dynamically by the HTTP handlers and the
#: preview parsers: they are listed explicitly so a refactor cannot drop them.
HIDDEN_IMPORTS = [
    "csv",
    "http.server",
    "socketserver",
    "sqlite3",
    "urllib.request",
    "xml.etree.ElementTree",
    "zipfile",
]

#: ``frontend/`` is served straight from the bundle by ``backend.server``;
#: ``assets/`` backs ``GET /favicon.ico`` so the frozen build serves the same ICO
#: Windows embeds in the executable, and carries ``assets/seed/orgunits.json`` -
#: the committed OrgUnit seed snapshot ``backend.config.ORGUNIT_SEED_PATH`` reads
#: when no local ``data/orgunits.json`` override exists, so a freshly unpacked
#: executable maps records offline out of the box.
DATAS = [
    (str(ROOT / "frontend"), "frontend"),
    (str(ROOT / "assets"), "assets"),
]

#: Committed EPFL-crimson artwork. The ICO carries every standard Windows size
#: (256, 128, 64, 48, 32, 16) so Explorer's 48 px large-icon view keeps the badge
#: instead of falling back to the default PyInstaller icon.
ICON_ICO = ROOT / "assets" / "icon.ico"
ICON_ICNS = ROOT / "assets" / "icon.icns"


def _icon(path: Path):
    """Icon path for PyInstaller, or ``None`` when the asset is missing."""
    return str(path) if path.is_file() else None


analysis = Analysis(
    [str(ROOT / "run.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "tkinter"],
    noarchive=False,
)

pyz = PYZ(analysis.pure)

#: One self-contained executable: handing ``binaries``/``datas`` to ``EXE`` is
#: what PyInstaller calls ``--onefile``.
exe = EXE(
    pyz,
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    [],
    name="ENAC-IT4R-Harvester",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=_icon(ICON_ICO),
)

if sys.platform == "darwin":
    app = BUNDLE(
        exe,
        name="ENAC-IT4R-Harvester.app",
        icon=_icon(ICON_ICNS),
        bundle_identifier="ch.epfl.enac.it4r.harvester",
        info_plist={
            "CFBundleName": "ENAC-IT4R-Harvester",
            "CFBundleDisplayName": "ENAC-IT4R Harvester",
            "CFBundleShortVersionString": APP_VERSION,
            "CFBundleVersion": APP_VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
            "NSHumanReadableCopyright": "EPFL ENAC-IT4R",
        },
    )

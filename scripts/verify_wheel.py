"""Build the wheel and prove the receipt templates travel inside it.

``importlib.resources`` reads ``printing/templates`` at runtime, so a wheel
without those files would fail only after installation.  This script:

1. builds a wheel with ``uv build`` in an isolated build environment (the
   project virtualenv is not modified);
2. checks every template entry exists in the archive and is not empty;
3. extracts the wheel to ``.tmp/wheel-check`` and imports ``pharmadesk`` from
   that directory in a separate process, then reads all templates through the
   same ``importlib.resources`` path the application uses.

Requires ``uv`` on PATH; ``hatchling`` comes from the isolated build env.

Run:  .venv\\Scripts\\python.exe scripts\\verify_wheel.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / ".tmp" / "dist"
CHECK = ROOT / ".tmp" / "wheel-check"
TEMPLATE_PREFIX = "pharmadesk/printing/templates/"
TEMPLATES = (
    "measure.js",
    "receipt.css",
    "receipt.html",
    "receipt_banner.html",
    "receipt_item_row.html",
    "receipt_meta_row.html",
    "receipt_note.html",
    "receipt_total_row.html",
)

PROBE = """
import sys
from pathlib import Path

site = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(site))

import pharmadesk

assert Path(pharmadesk.__file__).resolve().is_relative_to(site), pharmadesk.__file__

from pharmadesk.printing import html as receipt_html

names = sys.argv[2:]
for name in names:
    text = receipt_html._template(name)
    assert text.strip(), name
assert "__pharmadeskMeasureState" in receipt_html.read_measure_script()
print("imported from:", ascii(str(pharmadesk.__file__)))
print("templates read through importlib.resources:", len(names))
"""


def _build() -> Path:
    if shutil.which("uv") is None:
        raise SystemExit("uv is required to build the wheel (hatchling runs isolated).")
    DIST.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(DIST)],
        cwd=ROOT,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    )
    if completed.returncode != 0:
        raise SystemExit(f"wheel build failed:\n{completed.stdout}")
    wheels = sorted(DIST.glob("pharmadesk-*.whl"), key=lambda path: path.stat().st_mtime)
    if not wheels:
        raise SystemExit(f"no wheel produced in {DIST}")
    return wheels[-1]


def _check_archive(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        missing = [name for name in TEMPLATES if f"{TEMPLATE_PREFIX}{name}" not in names]
        if missing:
            raise SystemExit(f"templates missing from wheel: {', '.join(missing)}")
        empty = [name for name in TEMPLATES if not archive.read(f"{TEMPLATE_PREFIX}{name}").strip()]
        if empty:
            raise SystemExit(f"empty templates in wheel: {', '.join(empty)}")
    print(f"wheel: {wheel.name} ({wheel.stat().st_size} bytes), {len(TEMPLATES)} templates")


def _check_import(wheel: Path) -> None:
    shutil.rmtree(CHECK, ignore_errors=True)
    site = CHECK / "site"
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(site)
    environment = {
        "PYTHONPATH": "",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "QT_QPA_PLATFORM": "offscreen",
        "TMP": str(ROOT / ".tmp"),
        "TEMP": str(ROOT / ".tmp"),
    }
    subprocess.run(
        [sys.executable, "-c", PROBE, str(site), *TEMPLATES],
        cwd=CHECK,
        env={**os.environ, **environment},
        check=True,
    )


def main() -> int:
    wheel = _build()
    _check_archive(wheel)
    _check_import(wheel)
    print("packaging check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

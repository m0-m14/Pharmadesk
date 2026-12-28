# ADR-0005: Python 3.12 64-bit as the designated runtime

- **Status:** Accepted
- **Date:** 2026-10-23
- **Related:** D-04, ARCHITECTURE §3

## Context

The development machine has three Python installations and an unrelated MSYS2 Python earlier on `PATH`:

- `python` → `C:\msys64\mingw64\bin\python.exe` (3.11.9, MSYS2)
- `py` default → 3.14
- `py -3.12` → CPython 3.12.8, 64-bit

PySide6 does not yet publish wheels for 3.14. MSYS2's Python links against its own runtime and is known
to break PySide6 and PyInstaller packaging. A desktop product shipped to pharmacies needs one predictable
interpreter.

## Decision

- Target **CPython 3.12, 64-bit**, official python.org build.
- Create a project-local virtual environment (`.venv`) in Phase P0. **Not created in this phase.**
- All commands are invoked through `py -3.12 -m ...` or the venv interpreter; never bare `python`.
- The application performs an **interpreter guard** at startup: reject non-3.12, reject 32-bit, and warn
  when `sys.executable` resolves to an MSYS2 path.
- Packaging (PyInstaller) is validated on this interpreter only.
- **All toolchain artifacts stay inside the project folder** (D-16, OD-28): the virtual environment at
  `D:\سيستم الصيدليه\.venv`, with `PIP_CACHE_DIR`, `PYTHONPYCACHEPREFIX`, `TMP` and `TEMP` redirected to
  project-local folders. The interpreter *binary* is read from the existing `C:` installation; reading an
  installed interpreter is permitted, creating any file outside the project folder is not.
- `scripts\dev.ps1` sets those variables for every command; nothing is installed globally with `pip`.

## Consequences

**Positive**
- PySide6, SQLAlchemy and PyInstaller are all supported and reproducible.
- Avoids a class of "works on my machine" failures caused by MSYS2 DLLs.
- Pinned runtime simplifies support.

**Negative**
- 3.14 features are unavailable.
- Developer must remember the launcher flag (mitigated by scripts and the guard).
- The interpreter itself remains installed on `C:`, so the build machine is not fully `C:`-independent;
  the shipped product bundles its own interpreter and therefore does not depend on this.

## Alternatives considered

1. **3.14** — no PySide6 wheels yet; rejected for now.
2. **MSYS2 3.11** — rejected: packaging and DLL risks.
3. **Embeddable Python** — rejected for development; considered only for distribution if needed.

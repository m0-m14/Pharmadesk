# ADR-0015: Development workspace confinement (everything inside the project folder)

- **Status:** Accepted
- **Date:** 2026-10-23
- **Related:** D-16, OD-01, OD-28, ARCHITECTURE §4, §7.1

## Context

The development machine has `C:` (237 GB) and `D:` (465 GB) as fixed local NTFS volumes. The project owner
wants to preserve space on `C:` and asked that **every file created by this work** live inside the folder
created for the project: `D:\سيستم الصيدليه`.

Development tools default to places outside the project: `%TEMP%`, `pip` cache, `__pycache__`, and the
Python installation itself on `C:`. Left alone, a project accumulates gigabytes of cache and temporary
data on the system volume, and support cannot tell which files belong to the project.

This is explicitly a **development-machine** rule. It says nothing about where a customer installation
stores data — that remains configuration-driven and is decided separately in OD-01.

## Decision

1. **Created files stay inside the project folder.** Source, virtual environment, dependency cache,
   build output, temporary files and development runtime data are created under
   `D:\سيستم الصيدليه` only. Nothing is written to `C:` and nothing is created elsewhere on `D:`.
2. **Development layout**

   ```
   D:\سيستم الصيدليه\
   ├─ docs\  resources\  scripts\  src\  tests\
   ├─ .venv\        virtual environment
   ├─ .tmp\         temporary files and test databases
   ├─ .cache\       pip\ and pycache\
   ├─ .build\       packaging work output
   └─ .devdata\     development-only data (gitignored, never shipped)
      ├─ data\  logs\  backups\  exports\
   ```

3. **Environment redirection** for every project command: `TMP`, `TEMP`, `PIP_CACHE_DIR` and
   `PYTHONPYCACHEPREFIX` point inside the project. Set in `scripts\dev.ps1` and asserted by tests.
4. **Interpreter:** CPython 3.12 remains installed on `C:` and is used read-only. Reading an interpreter
   creates no files; there is no requirement to relocate it. If any tool creates a file outside the
   project, it must be redirected or recorded in `docs/OPEN_DECISIONS.md`.
5. **No global installs:** packages are installed only into the project venv, never system-wide.
6. **Production separation:** the application resolves its data, log and backup roots from configuration
   (OD-01). It must not hardcode `D:`, the developer path, or `.devdata`. Tests assert that
   `data_root_comes_from_configuration`.
7. **Nothing outside may be modified.** The restaurant POS and unrelated folders on `D:` are never read
   or written.

## Consequences

**Positive**
- Disk usage is visible and contained; `C:` stays untouched.
- Deleting the project folder cannot leave stray caches on the system drive.
- Development can be reset by removing `.venv`, `.cache`, `.tmp`, `.build` and `.devdata`.
- Clear separation between development data and shipped product behaviour.

**Negative**
- Every tool with a user-profile default must be redirected (pip, temp, pycache, test runners, packagers).
- Some third-party tools may refuse redirection; each exception must be documented.
- `.devdata` inside the project could be mistaken for production data; it is gitignored and excluded
  from builds, and the docs state this explicitly.
- The development folder is on the same physical disk as `C:`, so it is not a backup of anything.

## Alternatives considered

1. **Leave tool defaults on `C:`** — rejected by the owner; wastes system space and hides artifacts.
2. **Create a sibling runtime root (`D:\PharmaDesk`) for development data** — rejected: the owner wants
   everything inside the folder created for the project.
3. **Require `D:` on customer machines** — rejected: a customer constraint that has nothing to do with
   the space concern; installed paths stay configurable (OD-01).

## Verification

- `tests_create_no_files_outside_project_folder` — filesystem watch over a full test run.
- `dev_script_redirects_pip_temp_and_pycache` — environment assertions.
- `data_root_comes_from_configuration` — no hardcoded drive or developer path in `src/`.
- Manual: review of `D:\` and `C:\` before/after a build in P9.

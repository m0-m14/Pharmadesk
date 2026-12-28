# ADR-0012: Staged Excel/CSV import with preview, row-level errors, and explicit conflict policy

- **Status:** Accepted
- **Date:** 2026-10-23
- **Related:** ARCHITECTURE §14, OD-19

## Context

There is no licensed Egyptian medicine/price database available to this product, so the catalogue must be
created by hand or imported from spreadsheets the pharmacy already has. Those files are inconsistent:
Arabic and English names, missing barcodes, text-formatted numbers, Arabic-Indic digits, mixed date
formats, duplicate rows, and products that already exist. A naive importer silently overwrites prices and
opening stock, which is how data disasters happen in pharmacies.

## Decision

A three-stage workflow, all local files:

1. **Stage (dry run)** — parse into `import_jobs` / `import_job_rows`; nothing is written to products or
   stock. Row statuses and Arabic error messages are persisted.
2. **Preview** — counts by status, filterable rows, exportable error report, optional fix-and-revalidate.
3. **Commit** — batched transactions (200 rows), idempotent by `(job_uid, row_no)`, resumable after a
   crash.

Rules:

- `.xlsx` via openpyxl; `.csv` with encoding/delimiter detection; ≤ 20 000 rows.
- Arabic-Indic digits normalized; dates accepted as `YYYY-MM-DD` or native Excel dates; merges rejected.
- Duplicate barcode/`internal_code` within the file flags **all** occurrences.
- Existing records follow an explicit policy: `skip` (default), `update_safe_fields` (names/category/
  manufacturer only), or `fail`. Prices and stock are never changed implicitly.
- Opening stock posts `import_opening` movements into batches; a missing batch/expiry is a row error.
- Provenance (`import_job_id`) stored on created products/batches.
- Error report export matches the staged rows exactly (golden-file tested).

## Consequences

**Positive**
- Nothing is destroyed by a bad file; the user sees exactly what will happen.
- Errors are actionable, row-specific, and Arabic.
- Retry and crash recovery cannot duplicate rows.

**Negative**
- More tables and UI work than a one-shot importer.
- Two-pass commit is slower than a bulk copy.
- Users may need to fix and re-upload files (correct behaviour).

## Alternatives considered

1. **Direct bulk import** — fast but unforgiving; rejected.
2. **Import into staging tables and `INSERT ... SELECT`** — same safety, but weaker row-level reporting and
   resumability.
3. **Pandas-based pipeline** — heavy dependency, dtype surprises with Arabic text and decimals; rejected.

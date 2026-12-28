# PharmaDesk — Architecture Document

| Field | Value |
|---|---|
| Document | `docs/ARCHITECTURE.md` |
| Version | 2.5 (single injected clock for every persisted time write, CLK-02) |
| Date | 2026-11-03 |
| Status | Implementation in progress; expiry lifecycle closure applied and destruction workflow remains analysis-only. |
| Scope | Architecture, data model, offline strategy, import, security, roadmap |
| Product | Arabic RTL Windows desktop pharmacy management system (Egypt, EGP) |
| Target stack | Python 3.12, PySide6 (Qt Widgets), SQLite, SQLAlchemy 2.0, Alembic |
| Repository | `D:\سيستم الصيدليه` (no Git repository yet — `git init` explicitly deferred) |

> This document is the single source of truth for design decisions until a new ADR supersedes it.
> Any unresolved item is recorded in `docs/OPEN_DECISIONS.md`; nothing is invented or assumed silently.

---

## 1. Purpose, scope and non-goals

### 1.1 Purpose

A commercial, offline-first pharmacy management system for independent and medium-sized pharmacies in
Egypt. One computer per pharmacy for the first release, Arabic RTL UI, one-time purchase model with
optional paid updates and support.

### 1.2 In scope (initial release)

Catalogue and barcodes, multi-level packaging units, batches and expiry, purchases, cash sales (POS),
credit sales with customer accounts and receivables (partial/full settlement, statements, aging, returns
and write-off), returns, stock adjustments, cashbox and shifts, users/roles/audit, reports, Excel/CSV
import, backup/restore, printing of receipts and reports.

### 1.3 Explicit non-goals (initial release)

- No cloud server, no active synchronization, no mandatory internet dependency.
- No automatic licensing enforcement, no online activation, no phone-home.
- No multi-branch (`D-06`); no installment plans or interest.
- No distributor/medicine-database integrations, no government or tax APIs.
- No inventory counting sessions, no insurance/co-pay, no e-commerce.
- No installer, EXE, database file, migrations or application code in this phase.

---

## 2. Approved decisions (baseline)

| ID | Decision | Status |
|---|---|---|
| D-01 | `Decimal` in domain; money stored as `INTEGER` at 1/10000 EGP; `float` forbidden in money paths | Approved |
| D-02 | Moving weighted average cost (WAC) for COGS and valuation, plus real cost retained per batch. Final accounting treatment requires an Egyptian accountant's review | Provisionally approved |
| D-03 | PySide6 with **Qt Widgets** (not QML); Arabic RTL, simple and clear for cashiers | Approved |
| D-04 | Official CPython 3.12, 64-bit, project-local virtual environment (not created yet) | Approved |
| D-05 | **Credit sales are in v1:** customers, receivables ledger, partial/full settlement, statements, credit-sale returns, aging and bad-debt write-off; a credit sale never records the unpaid amount as cash (§10.5, §11.3) | Approved |
| D-06 | Multiple branches out of scope for v1 | Deferred |
| D-07 | No assumed tax rate or unverified legal requirement; configurable and explicitly unresolved | Not final |
| D-08 | Practical, configurable receipt template; no invented mandatory fields; content validated before any compliance claim | Provisional |
| D-09 | Stock may not go negative by default; an authorised user may override with a written reason, which records user/time/product/quantities, posts to a system shortage batch, and is audited (§10.3, §11.3, ADR-0008) | Approved (revised) |
| D-10 | **Expired stock is a hard sale block.** A batch is sellable through the end of its expiry date; the block starts the next day (month/year-only expiry normalised to month end). FEFO uses only active, non-expired stock. No warning-only path, confirmation, admin override or permission can bypass it; batches expiring within 90 days remain sellable with a warning | Approved (final owner decision 2026-11-02) |
| D-11 | No licensing mechanism now; future expiry must never block data access, export or restore | Deferred |
| D-12 | Runtime data outside the source and install folders, reliable Windows location, correct permissions, clear backup strategy; final path pending multi-user review (OD-01) | Approved with review |
| D-13 | Code-signing certificate deferred to commercial distribution | Deferred |
| D-14 | Western digits (0–9) for codes, barcodes, prices and receipt amounts; Arabic-Indic input normalized; RTL presentation preserved | Provisionally approved |
| D-15 | `ROUND_HALF_UP` at defined rounding points; document rules and test invoice-total == sum of lines | Approved in principle |
| D-16 | **Development workspace confinement.** Every file created during development lives inside `D:\سيستم الصيدليه` — source, venv, caches, temp, dev database, dev logs, dev backups, build output. No writes to `C:` and nothing created elsewhere on `D:`. This is a **development-machine** rule only; customer runtime paths are configuration-driven (OD-01) | Approved (owner instruction) |
| D-17 | **EPTTS boundary.** PharmaDesk owns commercial stock, invoices, accounts, cost and shifts. EPTTS is the official source for individual tracked-pack status. No API, web scraping, unverified integration, Pack Entity or serial-tracking migration in v1, and no EDA/EPTTS compliance claim. A future official integration must treat `Active` as dispensable after verification and hard-block `Already Dispensed`, `Recalled`, `Expired` and `Unknown`, quarantining recalled/expired packs | Approved (owner decision 2026-11-02) |

All other numbered items referenced below as `OD-nn` live in `docs/OPEN_DECISIONS.md`.

---

## 3. Environment and project audit (2026-10-23)

### 3.1 Project directory

- Path: `D:\سيستم الصيدليه` ("Pharmacy System"), verified by Unicode code points.
- Volume: `D:` is a **fixed local NTFS disk** (465 GB total, 282 GB free on 2026-10-23).
- Contents at audit time: **empty** — no files, no hidden/system files, no subdirectories.
- No Git repository, no dependencies, no tests, no database file, no assets.
- No pre-existing code or data requires preservation.
- **Development confinement (D-16):** every file created during development — source, environment, caches,
  temporary files, development database, development logs and backups, build output — stays inside this
  folder. `C:` is not used at all (space saving), and no development file is created elsewhere on `D:`.
  This does **not** constrain customer installations; their data paths are configurable (OD-01).

### 3.2 Host environment

| Item | Finding | Consequence |
|---|---|---|
| `python` on PATH | `C:\msys64\mingw64\bin\python.exe` (MSYS2, 3.11.9) | **Must not be used** for this project |
| `py` default | 3.14 | PySide6 does not support 3.14 yet |
| `py -3.12` | CPython 3.12.8, 64-bit | **Designated interpreter** (D-04) |
| OS | Windows 11 Pro, build 26200 | Target platform |
| Locale | `en-US` (system + UI) | Arabic/RTL must be enforced by the application, never inherited |
| `D:` volume | Fixed local NTFS, 465 GB (282 GB free) | Development workspace root; all created files stay inside the project folder (D-16) |
| `C:` volume | Fixed local NTFS, 237 GB | **Read-only dependency** (Python interpreter only); no development writes (D-16) |
| SQLite (bundled) | 3.46.0 | Supports `STRICT`, `VACUUM INTO`, `RETURNING` |
| Git | 2.55.0 | Available; repository initialization deferred |
| Inno Setup | 6 and 7 present | Packaging toolchain available for later phases |
| Printers | `XP-80C`, `POS-80` (80 mm thermal), PDF/XPS | Thermal Arabic printing is a real technical risk (`OD-08`) |

### 3.3 Risks identified by the audit

1. Wrong-interpreter drift (MSYS2 / 3.14) silently breaking packaging → hard runtime guard required.
2. English OS locale hides RTL defects → layout direction and Arabic rendering must be asserted in tests.
3. Arabic support on 80 mm ESC/POS printers unproven on this hardware.
4. No licensed Egyptian medicine/price database supplied → catalogue entry UX and import quality are
   critical success factors, not secondary features.

---

## 4. Project isolation rules

- Work only inside `D:\سيستم الصيدليه`.
- Never read, modify, copy, delete or reuse anything from the restaurant POS (`D:\سيستم المطعم`,
  `D:\سيستم الم.restaurant_system`, `D:\pizza-pos`) or any other project.
- No shared database, credentials, secrets, customer data, configuration or assets.
- Do not reset or re-initialize Git without explicit approval. No Git repository exists today.
- Preserve existing files; no file may be overwritten without first checking for conflicts.
- **Everything created stays inside `D:\سيستم الصيدليه` (D-16).** Source, virtual environment, dependency
  cache, temporary files, development database, development logs, development backups, build output and
  installers are all created under this folder. Nothing is written to `C:`, and nothing is created
  elsewhere on `D:`.
- The only `C:` interaction is *reading* the installed CPython interpreter and Windows system libraries.
  No bytecode, cache or configuration is written there: `PYTHONPYCACHEPREFIX`, `PIP_CACHE_DIR`, `TMP`
  and `TEMP` are redirected inside the project for all project commands (see `OD-28`).
- If a tool insists on using `C:` or another `D:` path (for example a user-profile default), stop and
  record it in `docs/OPEN_DECISIONS.md` instead of silently accepting the write.
- This confinement applies to **development only**. Customer installations resolve their data, log and
  backup roots from configuration (OD-01); the application must never hardcode the development path or
  the `D:` drive.

---

## 5. Architecture principles

### 5.1 Layering and dependency rule

```
            ui  ──────►  application  ──────►  domain
             ▲                ▲
             │                │  ports (typing.Protocol)
        infrastructure ───────┘
   (SQLAlchemy, printing, backup, import, security, filesystem)
```

Rules:

1. `domain/` depends only on the Python standard library (`decimal`, `datetime`, `dataclasses`,
   `enum`, `uuid`, `typing`). It never imports PySide6, SQLAlchemy, Alembic, openpyxl or `os.environ`.
2. `application/` orchestrates domain objects and calls ports. It owns transaction boundaries,
   authorization checks and audit emission. It never imports PySide6.
3. `ui/` renders state and forwards user intent to exactly one use case. It performs no pricing,
   stock or SQL computation.
4. `infrastructure/` implements ports; nothing depends on it except the composition root.
5. The composition root (`bootstrap/container.py`) is the only place where concrete classes are
   wired. No dependency-injection framework.
6. No global mutable state, no module-level DB connection, no business logic in Qt slots.
7. Time comes from an injected `Clock` port. Every persisted timestamp, business date,
   document-number period and business-day UI default is derived from the clock bound to the
   active unit of work (`clock_scope`), never from the operating-system clock directly (CLK-02).

### 5.2 Transaction style

One user action = one use case = one database transaction. Use cases are transaction scripts with
explicit ordering; domain objects hold invariants, not persistence knowledge. This keeps a
solo-maintained codebase understandable and makes every write auditable and replay-safe.

### 5.3 Offline-first

The local SQLite database is the source of truth. No feature in the initial release may fail because
the network is unavailable. There is no telemetry, no remote configuration and no mandatory login
server.

---

## 6. Module responsibilities

| Module | Responsibility | Forbidden |
|---|---|---|
| `ui/` | Screens, dialogs, view models/presenters, Arabic strings, RTL layout, keyboard shortcuts, barcode-wedge input handling | Business rules, SQL, pricing math, direct file access |
| `application/` | Use cases, Unit of Work, permissions checks, audit emission, transaction boundaries, credit and settlement orchestration, error mapping to Arabic messages | Qt imports, raw SQL in use cases |
| `domain/` | Entities, value objects (`Money`, `Quantity`, `Barcode`), invariants, FEFO policy, costing policy, receivables and credit-limit policy, return/void policy, numbering rules | Persistence, I/O, OS clock |
| `infrastructure/persistence` | SQLAlchemy models, mappers, repositories, query objects, PRAGMAs, migrations, integrity checks | Business decisions |
| `infrastructure/printing` | `ReceiptPrinter` port implementations (Qt text/PDF, ESC/POS raster), versioned templates, print audit | Stock/money mutation |
| `infrastructure/backup` | Backup creation, manifest, verification, retention, restore orchestration | Destructive restore without confirmation |
| `infrastructure/import` | Template parsing, validation, staging, commit batching, error export | Direct quantity overwrite |
| `infrastructure/security` | Argon2id hashing, lockout, DPAPI machine secrets, log redaction | License enforcement |
| `infrastructure/diagnostics` | Rotating logs, support bundle, crash handler, integrity report | Collecting data without consent |

Deliberately **not** in v1: `sync/` and `licensing/` packages. No outbox, no sync client, no licensing
code. They are added only when their own phase is approved, with a documented v1 benefit (see §17, §18).

---

## 7. Folder structure (planned)

```
D:\سيستم الصيدليه\
├─ pyproject.toml
├─ README.md
├─ .gitignore  .editorconfig  .gitattributes
├─ docs/
│  ├─ ARCHITECTURE.md  GLOSSARY_AR.md  OPEN_DECISIONS.md
│  ├─ ADR/  qa/
├─ src/pharmadesk/
│  ├─ __main__.py
│  ├─ bootstrap/        (container.py, startup.py, paths.py, interpreter_guard.py)
│  ├─ domain/           (money.py, quantity.py, identifiers.py, clock.py, errors.py,
│  │                     catalogue/, inventory/, sales/, purchasing/, receivables/, cash/, identity/, audit.py, ports.py)
│  ├─ application/      (uow.py, auth.py, permissions.py,
│  │                     catalogue/, inventory/, sales/, credit/, purchasing/, cash/, backup/, imports/, reports/)
│  ├─ infrastructure/
│  │  ├─ persistence/   (models/, repositories/, migrations/, session.py, integrity.py)
│  │  ├─ printing/  backup/  imports/  security/  diagnostics/  filesystem/
│  ├─ ui/
│  │  ├─ app.py  theme/ (rtl.qss, fonts/)  widgets/  dialogs/
│  │  └─ screens/       (login, dashboard, pos, products, purchases, customers, receivables, returns,
│  │                     inventory, shifts, reports, settings, import_wizard)
│  └─ (no sync/ or licensing/ packages in v1)
├─ resources/           (icons, receipt templates, fonts, locale/ar.json)
├─ tests/               (unit/, integration/, ui/, fixtures/, crash/)
└─ scripts/             (dev.ps1, backup_restore_drill.py, seed_demo_data.py)
```

### 7.1 Development workspace layout (D-16)

Everything created during development stays inside the project folder:

```
D:\سيستم الصيدليه\
├─ docs\  resources\  scripts\  src\  tests\
├─ .venv\              virtual environment
├─ .tmp\               temporary files, test databases
├─ .cache\             pip\ and pycache\
├─ .build\             PyInstaller work/spec output
└─ .devdata\           development-only runtime data (gitignored, never shipped)
   ├─ data\            pharma.db + WAL
   ├─ logs\
   ├─ backups\
   └─ exports\
```

`.devdata` is a convenience for running the application locally; it is **not** the production layout.
It is a documented, development-only exception to D-12, justified by D-16 (keep all created files inside
the project folder to preserve `C:` space). Installed builds resolve their roots from configuration and
use the standard Windows location chosen in OD-01 (not this folder, not a hardcoded `D:` path). Path
resolution is a single port, so tests, development and production differ only by configuration.

---

## 8. Runtime topology

- Single desktop process, single pharmacy, single installation (`install_id`).
- UI thread owns all widgets. It never performs blocking I/O.
- One dedicated **writer** connection on a DB worker; N **reader** connections for reports/search
  (WAL allows concurrent readers). Process-wide write lock inside the Unit of Work.
- Long operations (import, backup, restore verification, printing) run on `QThreadPool` workers and
  communicate progress through Qt signals.
- Barcode scanner is treated as a keyboard-wedge device: fast keystroke buffering plus Enter, with a
  manual entry fallback.

---

## 9. Data conventions

| Concern | Convention |
|---|---|
| Primary keys | `id INTEGER PRIMARY KEY` |
| External identity | `uid TEXT` — a 26-character ULID, generated client-side from caller-supplied timestamp and 10 random bytes; unique and used for idempotent posting, returns, reprints and audit. The domain does not read a clock, entropy source, or perform I/O. |
| Timestamps | Stored UTC as ISO-8601 `TEXT` (`YYYY-MM-DDTHH:MM:SS.sssZ`); rendered in `Africa/Cairo` |
| Business date | `business_date DATE` derived from the open shift; used for reporting and shift close |
| Money | `INTEGER`, unit = 1/10000 EGP (`MONEY_SCALE = 4`); displayed with 2 decimals (unit costs up to 4). Infrastructure maps it with a SQLAlchemy `TypeDecorator` to and from `Money` without float conversion. |
| Quantity | `INTEGER`, unit = 1/1000 base unit (`QTY_SCALE = 3`). Infrastructure maps it with a SQLAlchemy `TypeDecorator` to and from `Quantity` without float conversion. |
| Rounding | `ROUND_HALF_UP`, applied only at defined boundaries (line net, invoice total), adjustment recorded in `rounding_adj` |
| Deletion | Hard delete only for never-posted drafts; posted documents are reversed, never deleted. No tombstones in v1 |
| Identity and audit | `uid` (unique, client-generated) plus `created_at` and `updated_at` on mutable tables. No sync-only columns (`server_rev`, `origin_device_id`) in v1 |
| Immutability | `stock_movements`, `audit_log`, `payments`, `cash_movements`, `customer_ledger`, `supplier_ledger`, `negative_stock_overrides` are append-only |
| Receivables | A credit sale debits `customer_ledger` by the invoice total and credits it by any down payment; cash moves only for money actually received |
| Negative stock | Only through `negative_stock_overrides` (permission + reason); normal batches stay non-negative and the shortfall sits in a `SHORTAGE` batch |
| Naming | `snake_case` tables/columns; SQLAlchemy naming convention applied so Alembic can batch-rebuild safely |
| Text | UTF-8 everywhere; table level `STRICT`; `PRAGMA foreign_keys = ON` |
| Digits | Store ASCII digits only; normalize Arabic-Indic input on entry (D-14) |

P1-B implements the `MoneyType` and `QuantityType` SQLAlchemy `TypeDecorator` adapters in
`infrastructure/persistence/types.py`. Each adapter accepts only its matching domain value object (or
`None` for a nullable column), binds its exact storage integer, and recreates that same domain type on
read. The domain remains independent of SQLAlchemy.

---

## 10. Database schema (v2)

### 10.1 Platform

| Table | Key columns | Notes |
|---|---|---|
| `app_meta` | `key PK, value` | `install_id`, `device_id`, `db_created_at`, `app_min_schema`, `last_backup_at` |
| `alembic_version` | `version_num` | Managed by Alembic only |
| `settings` | `key PK, value_json, updated_at, updated_by` | Non-secret typed settings |
| `sequences` | `name, period, last_value` | Per document type and year; incremented inside posting transaction |
| `users` | `uid, username UNIQUE, full_name, password_hash, role_id, is_active, must_change_password, failed_count, locked_until, last_login_at` | Argon2id hash with embedded parameters |
| `roles` | `code UNIQUE, name_ar, is_system` | Five seeded roles |
| `permissions` | `code PK, name_ar` | Namespaced codes |
| `role_permissions` | `role_id, permission_id` | Composite PK |
| `audit_log` | `id, ts, user_id, action, entity_type, entity_uid, before_json, after_json, reason, chain_hash` | Append-only, hash-chained |
| `backup_log` | `path, sha256, bytes, kind, app_version, schema_version, created_at, verified_at` | Backup/restore traceability |

### 10.2 Catalogue

| Table | Key columns |
|---|---|
| `categories` | `parent_id, name_ar, is_active` |
| `manufacturers` | `name, country` |
| `products` | `uid, internal_code UNIQUE, name_ar, name_en, scientific_name, form, strength, manufacturer_id, category_id, base_unit_name, is_prescription, tax_category, min_stock_base, is_active, cost_wac, retail_price, on_hand_base, import_job_id` |
| `product_units` | `product_id, name_ar, factor_to_base, retail_price, barcode, is_default_sale, is_default_purchase` |
| `barcodes` | `barcode UNIQUE, product_id, unit_id, is_primary` |
| `product_price_history` | `product_id, unit_id, old_price, new_price, changed_by, changed_at, reason` |

`factor_to_base` is absolute relative to the smallest sellable unit (box = 200 tablets, strip = 10),
never chained. `on_hand_base` and `cost_wac` are caches; the ledger is authoritative.

### 10.3 Inventory

| Table | Key columns |
|---|---|
| `batches` | `uid, product_id, batch_no, expiry_date NULL, received_at, supplier_id NULL, purchase_item_id NULL, unit_cost_base, qty_received_base, qty_on_hand_base` — `CHECK (qty_on_hand_base >= 0 OR status = 'shortage')`; `status (active/quarantined/expired/writeoff/depleted/shortage; recalled reserved for an approved lifecycle workflow)`, `location`; `UNIQUE(product_id, batch_no, expiry_date)` |
| `stock_movements` | `uid, ts, business_date, product_id, batch_id, qty_delta_base, unit_cost_base, movement_type, ref_type, ref_id, reason, user_id, shift_id` |
| `stock_adjustments` / `stock_adjustment_items` | Document with `reason_code`, approver, per-line delta and batch |
| `negative_stock_overrides` | `uid, sale_item_id, product_id, requested_qty_base, available_qty_base, shortage_qty_base, reason, user_id, ts` — append-only |

**Fundamental rule:** every stocked unit lives in a batch. Products without expiry still use a batch
(`batch_no = 'DEFAULT'`, `expiry_date = NULL`). There is no "batchless stock" model. Each product has at
most one system `SHORTAGE` batch (`batch_no = 'SHORTAGE'`, `expiry_date = NULL`) holding a negative
quantity; it is created only by an authorised override and is settled by the next receipt (§11.3).

### 10.4 Purchasing

`suppliers` (`name, phone, address, tax_id NULL, opening_balance, balance, is_active`) →
`purchase_invoices` (`uid, doc_no, supplier_id, supplier_invoice_no, invoice_date, subtotal,
discount_total, tax_total, total, paid_total, status draft/posted/void, posted_by, posted_at`) →
`purchase_items` (`product_id, unit_id, factor, qty_units, qty_base, unit_cost_base, line_discount,
line_total, batch_no, expiry_date`) → creates `batches` and `purchase` movements.
Separate `purchase_returns` / `purchase_return_items` referencing original items and batches.
`supplier_ledger` (`uid, supplier_id, ts, entry_type purchase/payment/return/adjustment/opening, debit,
credit, ref_type, ref_id, user_id, notes`) is the append-only payable ledger; `supplier_payments` +
`supplier_payment_allocations` record settlement against invoices. `suppliers.balance` is a cache and
must equal the ledger sum.

### 10.5 Sales, customers and receivables

`customers` (`uid, code UNIQUE, name_ar, phone, phone2, address, credit_limit NULL, opening_balance,
balance, notes, is_active`) — `credit_limit NULL` means no limit, `0` means cash only (OD-29).
`customer_ledger` (`uid, customer_id, ts, business_date, entry_type
sale/payment/return/adjustment/opening/writeoff, debit, credit, ref_type, ref_id, user_id, notes`) is
append-only; its sum is the balance and `customers.balance` is a cache.

`sales` (`uid, doc_no, business_date, cashier_id, shift_id, customer_id NULL, type cash/credit,
subtotal, line_discount_total, invoice_discount, tax_total, rounding_adj, total, paid_total, due_total,
payment_status paid/partial/unpaid, status draft/posted/voided, void_of_uid NULL, notes`)
→ `sale_items` (`sale_id, product_id, unit_id, factor, qty_units, qty_base, unit_price,
unit_cost_wac, line_discount, line_tax, line_total, cost_total`)
→ `sale_item_batches` (`sale_item_id, batch_id, qty_base, unit_cost_base`) — FEFO trace, required for
exact returns.
`payments` (`uid, direction in/out, method cash/card/wallet, amount, tendered, change, reference,
sale_id, shift_id, ts, user_id`) records sale tender and sale refunds; split payments are several rows.
`customer_payments` (`uid, customer_id, amount, method, shift_id, ts, user_id, notes`) plus
`customer_payment_allocations` (`payment_id, sale_id, amount`) implement collection of credit invoices:
FIFO by invoice date by default, manual allocation with a permission. Each collection writes exactly one
cash movement; it is a distinct document from the sale tender in `payments`.
`sale_returns` / `sale_return_items` (`sale_item_id, qty_base, restock_batch_id NULL, disposition
restock/quarantine/destroy, refund_mode cash/credit_note, refund_amount`) → `sale_return` movements.

**Credit rules (D-05):**

- A cash sale has `customer_id NULL` and `paid_total == total`.
- A credit sale requires a registered customer. Posting debits `customer_ledger` by the invoice total and
  credits it by any down payment; `paid_total` is the down payment only and `due_total = total - paid_total`.
- `paid_total <= total`; an overpayment is a customer advance, never a negative due amount (OD-29).
- **A credit sale creates no cash movement for the unpaid amount.** `cash_movements` and `payments` are
  written only for money actually received; receivables are not cash.
- Collection attaches to the open shift, so the shift reconciles cash actually collected, not sales totals.
- A return against an unpaid credit sale issues a credit note against the receivable first; a cash refund
  is a separate, permissioned action with its own cash-out movement.

### 10.6 Cash and shifts

`cashboxes` (`name, is_default`) → `shifts` (`uid, cashbox_id, user_id, business_date, opened_at,
opening_float, closed_at, expected_cash, counted_cash, variance, status`) → `cash_movements`
(`uid, shift_id, direction, amount, category, ref_type, ref_id, user_id, ts`).
`expenses` (`category, amount, note, shift_id, user_id`). Shift close produces the Z-report; it is the
only place expected versus counted cash is reconciled. Only actual cash movements are recorded here;
credit invoices and receivables never enter the cashbox (`INV-18`).

### 10.7 Import

`import_jobs` (`uid, file_name, file_sha256, template_version, mode dry_run/commit, status,
conflict_policy, totals_json, created_by, started_at, finished_at, summary_json`) →
`import_job_rows` (`job_id, row_no, raw_json, status, action_taken, error_code, error_message_ar,
created_product_id`).

No synchronization tables exist in v1. They are added when the multi-device project is approved (§17).

### 10.8 Relationships (text ERD)

```
categories ─┬─< products >── manufacturers
            └─< products >──< product_units >──< barcodes

products ─< batches >── suppliers
products ─< stock_movements >── batches
products ─< product_price_history

suppliers ─< purchase_invoices ─< purchase_items >── batches
suppliers ─< purchase_returns  ─< purchase_return_items
suppliers ─< supplier_ledger ;  suppliers ─< supplier_payments ─< supplier_payment_allocations

customers ─< customer_ledger
customers ─< sales ─< sale_items ─< sale_item_batches >── batches
sales ─< payments ;  customers ─< customer_payments ─< customer_payment_allocations >── sales
sales ─< sale_returns ─< sale_return_items >── batches

cashboxes ─< shifts ─< cash_movements
users ─< shifts ;  users ─< audit_log
roles ─< role_permissions >── permissions ;  roles ─< users

import_jobs ─< import_job_rows

stocktake_sessions ─< stocktake_lines ─< stocktake_counts
stocktake_lines >── batches ;  stocktake_lines >── products
```

### 10.9 Stocktake (physical inventory)

| Table | Key columns |
|---|---|
| `stocktake_sessions` | `uid, doc_no UNIQUE, status counting/review/posted/cancelled, scope_type all/category/manufacturer, scope_value, is_blind, business_date, snapshot_at, snapshot_movement_id, started_by, reviewed_at/by, posted_at/by, cancelled_at/by, cancel_reason, notes` |
| `stocktake_lines` | `session_id, product_id, batch_id, expected_qty_base, counted_qty_base NULL, variance_qty_base NULL, unit_cost_base, variance_value NULL, reason_code NULL, notes, counted_at/by` — `UNIQUE(session_id, batch_id)` |
| `stocktake_counts` | Append-only count log: `session_id, line_id, batch_id, attempt_no, counted_qty_base, previous_qty_base, counted_by, counted_at` — `UNIQUE(line_id, attempt_no)` |

Creating a session freezes the expected quantity and batch cost for every batch with stock in
scope. Counting never writes stock. Posting applies every non-zero variance in one transaction
or none; a counted batch whose balance moved after the snapshot — or that received any movement
after `snapshot_movement_id` — refuses the whole session. A variance is a reconciliation value:
it never changes `unit_cost_base`, `cost_wac`, historical COGS or posted invoices. Uncounted
lines are never treated as zero.

### 10.10 Deferred tables (later phases)

`installment_plans`, `attachments`, and any licensing table (`D-11`).

---

## 11. Invariants

### 11.1 Financial

- **INV-01** Money is `Decimal`/integer only. `float` is forbidden in pricing, costing and cash paths.
- **INV-02** `sum(sale_items.line_total) + tax + rounding_adj == sales.total` (tested).
- **INV-03** A document's header, lines, allocations, movements, payments, cash movements, sequence
  increment and audit entry commit atomically or not at all.
- **INV-04** Every document has a `uid`; posting the same `uid` twice returns the existing document.
- **INV-05** Posted documents are immutable; correction is a reversal or return document with a
  reason, a permission check and an audit entry.
- **INV-06** Purchase cost at receipt is written once and never rewritten; each sale line snapshots the
  WAC used (`unit_cost_wac`).
- **INV-07** Cash movements always reference a shift; a shift is closed with expected and counted
  amounts and a recorded variance.
- **INV-08** Rounding happens only at the documented boundaries, always `ROUND_HALF_UP` (D-15).

### 11.2 Inventory

- **INV-09** Normal batches satisfy `qty_on_hand_base >= 0` (CHECK) and a service pre-check blocks the
  sale with a specific Arabic error naming the shortfall (D-09). Negative quantity exists only through
  the permissioned override in §11.3.
- **INV-10** Every quantity change appears once in `stock_movements` with type, reference and actor.
- **INV-11** `products.on_hand_base == SUM(batches.qty_on_hand_base) == SUM(movements.qty_delta_base)`;
  a read-only integrity check verifies this and reports drift, never auto-corrects.
- **INV-12** Expired batches are a **hard sale block** in Domain/Application (D-10). A batch is sellable through the end of its expiry date; the block begins the next calendar day. Month/year-only expiries are normalised to the last day of the month. If valid stock cannot cover a line and an expired active batch exists, `post_sale` refuses with an Arabic message naming the product, batch and expiry date. No confirmation, admin permission, negative-stock override or alternate sale path bypasses it. A GS1 barcode carrying an already-expired package is refused at scan time, even if other valid stock exists. Near-expiry batches (≤ 90 days) remain sellable with a warning.
- **INV-13** Allocation is FEFO over sellable stock only: `status = 'active'`, positive quantity, and no expiry or `expiry_date >= Clock.today()`; order by expiry ascending (NULLS LAST), `received_at`, and `id`. Expired batches are never candidates and never act as a fallback. The comparison uses the injected current clock day, **not** `shift.business_date`, so an open shift running past midnight cannot keep expired stock sellable.
- **INV-14** A customer return defaults to `quarantine` and does not re-enter sellable stock automatically. `restock` is allowed only for a safe batch, with a non-empty documented inspection reference and the `inventory.restock_after_inspection` permission; expired, damaged, recalled, written-off or already-quarantined stock is forced to `quarantined` even if `restock` was requested. `destroy` adds no stock. A void restores the originating batch but keeps unsafe stock `quarantined`.
- **INV-15** Stored `active` is an administrative state, not proof of saleability. Expiry is a derived state computed from `expiry_date` and the injected clock; stored status is never rewritten merely because time passed, and no scheduled job is required. Every sellable-stock query (`catalog._available_base`, POS picker, FEFO, reports, reorder alerts) filters expired/quarantined/recalled stock.
- **INV-16** Physical stock (`Product.on_hand_base`, `Batch.qty_on_hand_base`) includes expired/quarantined units. Valuation and `total_stock_value` remain physical and historically stable; `stock_report` exposes separate `sellable_on_hand`/`sellable_value`, and `low_stock_report`/dashboard reorder counts use sellable stock only. The independent `expiry_report` includes expired and quarantined/recalled positive batches.
- **INV-17** Purchases and positive adjustments may not add quantity to a batch that is `quarantined`, `recalled`, `writeoff`, or computed expired. A new batch or a documented release is required. Write-off/quarantine execute in one transaction; a failure leaves no partial quantity, no movement and no audit entry.
- **INV-18** Destruction workflow is analysis-only (ADR-0009) until a pharmacist/authority approves its fields, documents and approvals. The current expiry write-off records quantity, reason, approver and an audit event but does not claim to replace an official destruction record.
- **INV-15** Document numbers are allocated inside the posting transaction; gaps after rollback are
  acceptable and documented (no gapless guarantee).

### 11.3 Receivables, credit and negative stock

- **INV-16** For every posted sale `paid_total <= total` and `due_total = total - paid_total`; a credit
  sale requires a customer.
- **INV-17** `customers.balance == SUM(customer_ledger.debit) - SUM(customer_ledger.credit)`; the same
  rule holds for `suppliers.balance` over `supplier_ledger`.
- **INV-18** A credit sale writes no cash movement and no `payments` row for its unpaid amount; shift
  expected cash reflects actual cash in/out only.
- **INV-19** A negative quantity is posted only after a permission check, a non-empty reason, an audit
  entry, and a `negative_stock_overrides` row recording user, time, product, requested, available and
  shortage quantities.
- **INV-20** The shortfall is held in one `SHORTAGE` batch per product and settled by the next receipt
  before positive stock is valued; the difference between the WAC used at sale and the actual receipt
  cost is recorded as `cost_variance`, never by rewriting history.

### 11.4 Physical stocktake

- **INV-21** A stocktake session freezes `expected_qty_base` and `unit_cost_base` at creation. Counting
  and re-counting append to `stocktake_counts`; no count attempt is overwritten and no counting action
  writes a stock movement.
- **INV-22** A blind session hides expected and variance values from every actor until review; after
  review they are visible only with `inventory.stocktake.post`. The rule is enforced in the service.
- **INV-23** Posting is atomic: every counted variance is applied in one transaction or none. If any
  counted batch changed balance, or received any movement after `snapshot_movement_id`, the session is
  refused with a conflict list and stays in `review`. A net-unchanged balance does not bypass the check.
- **INV-24** A stocktake never revalues stock: `batches.unit_cost_base`, `products.cost_wac`, historical
  `sale_items.unit_cost_wac`, COGS, profits and posted invoices are unchanged. The variance value is a
  reporting figure at the frozen batch cost.
- **INV-25** Uncounted lines keep their quantity. A gain is refused on expired, quarantined, recalled or
  written-off batches; a loss cannot drive a batch negative; a stocktake never creates a shortage batch
  or a negative-stock override.
- **INV-26** Sessions are retained forever. Posted sessions are immutable; cancellation is a state with a
  required reason and no stock effect. Re-posting a posted session is rejected without new movements.

---

## 12. Use case catalogue (application layer)

**Identity** — login, logout, change own password, admin reset password, create/disable user,
assign role, list audit.

**Catalogue** — create/update product, add barcode, define packaging units, change price (audited),
deactivate product, search products (name/scientific/barcode/code).

**Inventory** — receive purchase (draft → post), purchase return, adjust stock (count/damage/expiry),
transfer batch to quarantine, write off expired stock, list expiring, list low stock.

**Stocktake** — create a session (all/category/manufacturer, blind by default), count or re-count by
manual entry or barcode, review expected versus counted, assign a variance reason, post every variance
atomically, cancel with a reason, list and inspect sessions and conflicts.

**Sales** — open shift, add/scan item, change quantity/price (permission), apply line/invoice discount,
take split payments, post cash or credit sale, print receipt, reprint receipt, return items, void sale
(permission), close shift with Z-report.

**Customers and receivables** — create/update customer, set credit limit (permission), collect payment
with FIFO or manual allocation, print statement, view aging, write off a bad debt (permission + reason),
inquiry into the customer ledger.

**Cash** — record expense, deposit, withdrawal, list cash movements.

**Import** — select file, validate (dry run), review preview and errors, commit, export error report.

**Maintenance** — create backup, verify backup, restore backup, run integrity check, export data,
view diagnostics, manage settings.

**Future (not part of v1)** — synchronization operations, installment plans, insurance. No code or
schema is created for them now.

---

## 13. Offline durability, backup and recovery

### 13.1 SQLite configuration (applied and verified at startup)

`journal_mode = WAL`, `synchronous = FULL`, `foreign_keys = ON`, `busy_timeout = 5000`,
`wal_autocheckpoint = 1000`, `temp_store = MEMORY`, `trusted_schema = OFF`.
Startup sequence: file exists → `PRAGMA quick_check` → schema compatibility → PRAGMAs confirmed →
detect stale open shift → offer/recover last receipt if needed.

### 13.2 Crash and failure behavior

- Crash during posting → transaction rolls back; no partial document is visible.
- Crash after commit but before printing → document exists; reprint uses the same `uid`.
- Failed write → bounded `SQLITE_BUSY` retries, then a retryable Arabic error; the cart is preserved.
- Unhandled exception → correlation id logged, user-facing dialog, database untouched.
- Power loss → `synchronous = FULL` plus UPS advice; corruption is mitigated by backups, not by hope.

### 13.3 Backup

Create with the SQLite backup API into a temporary file → `PRAGMA integrity_check` → ZIP with
`manifest.json` (app version, schema version, `install_id`, UTC timestamp, SHA-256, row counts,
last document numbers).

The backup root is configuration-driven (OD-01), never inside the installation folder. During development
it is `D:\سيستم الصيدليه\.devdata\backups` (D-16); on a customer machine it is whatever OD-01 approves.
Triggers: before any migration, before import commit, at shift close (configurable), daily at first
login, and manual. Retention: 30 daily + 12 monthly, optional mirror to a second **physical** disk or
USB drive.

Verification: open the copy read-only, run `integrity_check`, compare schema version and counts,
write the result to `backup_log`.

Restore: explicit wizard → typed confirmation → auto-backup of the current database → restore into a
new file → verify → atomic replace → restart. No in-place overwrite of a live database.

Encryption at rest is out of v1 (`OD-01`), mitigated by Windows ACLs and optional BitLocker guidance.

### 13.4 Migrations

Forward-only with a mandatory **verified** pre-migration backup: `integrity_check` → backup →
`integrity_check` of the copy → DDL + version bump + backup-log row + `schema.migrate` audit in one
transaction → rollback on any failure. The application refuses to start when the database schema is
newer than the binary and never writes a backup in that case.

v1 → v2 (ADR-0016) is explicit SQL DDL in `infrastructure/persistence/migrations.py`. The `pysqlite`
driver implicitly commits before DDL, so the step opens its own `isolation_level = None` connection and
drives `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` itself; otherwise a failure could leave a half-migrated
file. Restoring an older archive upgrades it to the current version automatically after the restore.

Alembic remains a declared dependency but has no baseline (`alembic.ini`, `versions/`) yet. Adopting it
requires a superseding ADR; the policy above (backup, single transaction, forward-only, refuse newer)
stays regardless of the tool.

### 13.5 Implemented now vs later

| Capability | v1 | Later |
|---|---|---|
| Atomic local posting, `uid` idempotency | Yes | — |
| Backups, verification, restore wizard | Yes | Encrypted archives |
| Physical stocktake and reconciliation | Yes | Location-scoped counts, large-variance second approval |
| Cross-device stock sharing | No | Phase 11 |
| Sync metadata and outbox | No (no v1 benefit) | Added with the sync project |
| Licensing enforcement | No | Optional, never blocks data |

---

## 14. Excel/CSV import

**Template** `products_v1`, sheet `Products`, header row 1, data from row 2, ≤ 20 000 rows.
Columns: `internal_code`, `barcode`, `name_ar*`, `name_en`, `scientific_name`, `form`, `strength`,
`manufacturer`, `category`, `base_unit`, `sale_unit`, `units_per_package`, `sale_unit_barcode`,
`retail_price*`, `min_stock`, `is_prescription`, `tax_category`, `opening_qty`, `opening_cost`,
`batch_no`, `expiry_date`, `supplier`, `notes`. Optional sheet `Units` for multi-level packaging.

1. **Admit** — local file only; `.xlsx` via openpyxl; `.csv` with encoding and delimiter detection;
   file hash and template version recorded; unsupported structure fails before any write.
2. **Stage** — every row validated into `import_job_rows`; nothing touches products or stock.
3. **Validate** — structure → types (Arabic-Indic digits normalized, decimal separators, dates
   `YYYY-MM-DD` or native Excel dates, no merged cells) → semantics (price > 0, qty ≥ 0,
   `units_per_package` ≥ 1, plausible expiry, EAN-13 checksum as warning only) → references
   (manufacturer/category/supplier exist or "create missing" is explicitly chosen).
4. **Duplicates** — in-file duplicates flag all occurrences; existing records follow an explicit
   policy: `skip` (default), `update_safe_fields` (names/category/manufacturer only, audited), `fail`.
   Prices and stock are never changed implicitly.
5. **Preview** — counts by status, filterable rows, Arabic messages per row, exportable error report.
6. **Commit** — one transaction per 200 rows; idempotent by `(job_uid, row_no)`; resumable after a
   crash. Opening stock posts as `import_opening` movements into batches; missing batch or expiry is a
   row error, never a silent default.
7. **Summary** — created/updated/skipped/failed counts, error histogram, duration, created product
   IDs, provenance on products/batches, restricted "undo import" for rows without dependent movements.

---

## 15. Printing and hardware adapters

- `ReceiptPrinter` port with implementations: `QtTextPrinter` (text/PDF), `EscPosRasterPrinter`
  (QPainter → image → ESC/POS raster, the reliable path for Arabic), optional text-mode fallback.
- Versioned templates (`template_version` stored on the print record) so a reprint matches the original.
- `print_jobs` undergo audit: reprints record user, timestamp and reason.
- Barcode scanner: keyboard-wedge buffering plus manual entry; no driver dependency.
- Hardware capability must be verified on the actual `XP-80C` / `POS-80` devices (`OD-08`).

---

## 16. Security and audit

- **Hashing:** Argon2id (`m = 64 MiB`, `t = 3`, `p = 4`), parameters embedded in the hash, transparent
  rehash on successful login.
- **Lockout:** 5 failed attempts → 15-minute lock (configurable). Admin reset is audited.
- **Roles:** `ADMIN`, `PHARMACIST`, `CASHIER`, `STOREKEEPER`, `ACCOUNTANT` (read-only).
- **Permissions (namespaced, deny by default):** `sales.create`, `sales.credit`, `sales.discount`,
  `sales.price_override`, `sales.void`, `sales.return`, `inventory.adjust`, `inventory.writeoff`,
  `inventory.restock_after_inspection`, `inventory.stocktake`, `inventory.stocktake.post`,
  `inventory.stocktake.cancel`, `inventory.negative_override`, `purchases.post`, `purchases.return`,
  `catalogue.edit`,
  `catalogue.price_change`, `customers.edit`, `customers.credit_limit`, `credit.collect`,
  `credit.allocate_manual`, `credit.writeoff`, `import.commit`, `reports.cost`, `cash.expense`,
  `shift.close`, `admin.users`, `admin.backup`, `admin.restore`, `admin.settings`, `admin.audit`.
- **Enforcement:** service layer only; UI hiding is cosmetic.
- **Audit:** every mutation writes an append-only, hash-chained entry (`chain_hash = H(prev ‖ row)`);
  sensitive actions require a typed reason.
- **Logging:** rotating files, correlation ids, redaction filter (no passwords, no sensitive data);
  support bundle requires consent and excludes the database by default.
- **Secrets:** DPAPI for machine-level secrets; never in `settings`, logs or source control.
- **Configuration:** non-secret settings in `settings` and `appsettings.json`.

---

## 17. Future multi-device synchronization (design only)

**What v1 keeps, and why (v1 benefit must justify each item):**

| Kept in v1 | v1 benefit |
|---|---|
| `uid` on every document | Duplicate-post prevention and a stable reference for reprints, returns and audit |
| UTC timestamps | Correct ordering and reporting across date boundaries |
| Append-only ledger and reversals | Auditability and safe correction — required with or without sync |
| Deterministic FEFO policy | Correct allocation now; identical ordering later |

**Deliberately deferred until sync is designed:** `sync_outbox`, `applied_operations`, `sync_state`,
`server_rev`, `origin_device_id`, and soft-delete tombstones. None of them provides a v1 benefit, and each
can be added by a controlled migration when the multi-device project starts. The cost of adding them
later is a schema migration plus a backfill, which is accepted and documented.

**Target (not built):** server-authoritative **PostgreSQL** with a synchronization API. Devices push
ordered operations; the server validates invariants, assigns a monotonic revision, and devices pull
deltas by cursor.

**Required before multiple devices may share stock**

1. Server-side reservation (or a pending state) so two devices cannot promise the same batch units.
2. Server-owned numbering; device-prefixed document numbers to avoid collisions.
3. Merge rules: movements are additive and commutative; price changes are last-writer-wins with
   appended history; master-data edits use field-level version checks and reject with a visible diff.
4. At-least-once delivery with `op_id` deduplication for exactly-once effect; a retry/rejection UI.
5. Server-authoritative time with recorded device clock skew.
6. Daily reconciliation of device on-hand against the ledger; drift is reported, never silently fixed.
7. Migration path: seed the server from one authoritative device → others read-only until reconciled →
   one writer → all writers.
8. No claim that synchronization exists before it is built and tested.

---

## 18. Commercial model, licensing and updates

- One-time purchase for the core product; optional paid updates and support.
- **Licensing is not implemented now** (D-11). Future design: offline signed activation containing
  `install_id`, edition and support-until, verified locally, no phone-home.
- Expiry or absence of a license must never delete data, block access to records, block printing,
  block backup/restore, or block export. The owner always retains local administrative access.
- **Updates:** opt-in offline installers verified against a signed manifest (Ed25519) with SHA-256;
  pre-update automatic backup; documented rollback = reinstall previous version + restore that backup;
  schema is forward-only with an explicit app/schema compatibility matrix.
- **Data portability:** unconditional export (database copy plus Excel/CSV/JSON) at any time.

---

## 19. Egyptian pharmacy requirements — to be verified, not assumed

Nothing in this document constitutes a compliance claim. The following must be confirmed with a
pharmacy owner/pharmacist, an Egyptian accountant, the Egyptian Tax Authority, and the relevant health
authority before they are reflected in the product (`OD-11` … `OD-19`, `OD-21`, `OD-24`).

- VAT treatment of medicines versus cosmetics/non-medical items; required invoice tax fields.
- ETA e-invoicing/e-receipt obligations for retail pharmacies.
- Mandatory receipt content: pharmacy name, license number, tax registration, prescriber data.
- Controlled/narcotic drug registers and record-keeping obligations.
- Prescription retention rules and whether prescription data must be stored.
- Whether official pack prices constrain discounts and price display.
- Distributor return/credit-note practice and expiry write-off documentation.
- Barcode standard in use (EAN-13 versus GS1 DataMatrix on medicine packs).
- Insurance/co-pay needs and data-retention period.
- Credit-limit policy, bad-debt write-off approval and receivables aging conventions (`OD-29`, `OD-31`).

---

## 20. Performance budgets

| Operation | Budget |
|---|---|
| Post a sale (20 000 products) | ≤ 150 ms |
| Product search by name/barcode | ≤ 100 ms |
| Application startup | ≤ 3 s |
| Import 20 000 rows (commit) | ≤ 60 s |
| Backup (100 MB database) | ≤ 5 s |

---

## 21. Testing

See `docs/qa/test-plan.md`. Summary: strict domain unit tests, property-based tests for money,
quantities and FEFO, integration tests against temporary SQLite databases including migration
round-trips, crash-injection tests around posting, backup/restore drills, import golden files, RBAC
matrix tests, minimal `pytest-qt` smoke tests, and manual hardware checks. No test result may be
reported without execution.

---

## 22. Roadmap

| Phase | Scope | Gate |
|---|---|---|
| P0 | Project skeleton, venv, tooling, interpreter guard, ADR baseline | Lint/type/test commands run clean on the skeleton |
| P1 | Domain value objects, schema v1, Alembic baseline, UoW, sequences, audit, integrity check | Migration round-trip and UoW rollback tests pass |
| P2 | Users/roles/permissions, login, audit wiring, backup/verify/restore, startup recovery | Restore drill passes; lockout and RBAC tests pass |
| P3 | Catalogue, units, barcodes, Excel import wizard | 20 000-row fixture import with all error classes; dry run writes nothing |
| P4 | Suppliers, purchases, batches, adjustments, FEFO, hard expiry block, WAC, permissioned negative stock | Atomic purchase posting; FEFO property tests; expiry hard block on all sale paths; default negative block + audited override + shortage settlement |
| P5 | POS cash sales, payments, receipt printing, shifts, cashbox, Z-report | Sale posting within budget; reprint identical; shift reconciliation |
| P6 | Customers, credit sales, collections, allocation, statements, aging, bad-debt write-off | No cash movement for unpaid credit; balance equals ledger; aging reconciles |
| P7 | Returns, voids, expenses | Returns restore originating batch; credit returns reduce receivables before any refund |
| P8 | Reports and exports | Report totals reconcile with ledger |
| P9 | Hardening, crash drills, packaging, single-pharmacy pilot | 30-day soak with zero data loss |
| P10 | Optional licensing and signed updates | Never blocks data access or export |
| P11 | Sync service (separate project) | Section 17 criteria |

Phase ordering rationale: backup and recovery (P2) precede every data-creating feature.

---

## 23. Risks and assumptions

**Risks** — solo-maintainer scope; Arabic/RTL and bidi details in Qt; Arabic ESC/POS printing unproven
on the available hardware; no licensed medicine/price database; spreadsheet data quality; power-loss
corruption; antivirus false positives from PyInstaller; forward-only schema with long support tails;
regulatory uncertainty; credit defaults and bad-debt exposure; misuse of the negative-stock override;
scope creep toward e-invoicing, installment plans, insurance, loyalty, multi-branch.

**Assumptions** — one Windows PC per pharmacy; one cashier session at a time; keyboard-wedge scanner;
80 mm thermal printer; staff read Arabic; no internet required; one pharmacy per installation; EGP
only; no prescription-image archiving in v1; Western digits in the interface (D-14); credit is granted
only to registered customers with a configured limit.

---

## 24. Change and approval log

| Date | Version | Change | Approval |
|---|---|---|---|
| 2026-10-23 | 1.0 | Initial architecture baseline; D-01…D-15 recorded | Documentation approved by project owner |
| 2026-10-23 | 1.1 | D-16 added: all work and runtime data on `D:`, no writes to `C:`; runtime tree defined; OD-01 and OD-28 updated; ADR-0015 added | Owner instruction |
| 2026-10-23 | 1.2 | **Scope correction:** D-16 is a development-only workspace rule (all created files inside the project folder to save `C:` space). Customer runtime paths stay configuration-driven and open (OD-01). Development data moved to `.devdata\` inside the project | Owner clarification |
| 2026-10-23 | 2.0 | **Review applied:** decision statuses aligned with owner approval; sync metadata, outbox and licensing packages removed from v1 (ADR-0011 rewritten); credit-sale seam documented; data-location multi-user review added; open decisions condensed | Architecture review |
| 2026-10-23 | 2.1 | **Owner correction:** credit sales moved into v1 (D-05) with receivables, settlement, statements, aging and write-off; negative stock blocked by default but overridable with permission, reason, audit and shortage settlement (D-09); schema, invariants, permissions, roadmap and tests updated | Owner instruction |
| 2026-11-02 | 2.2 | **Owner decision correction:** D-10 and INV-12 updated so an expired batch warns the cashier and requires confirmation but is never automatically blocked from sale; FEFO still prefers valid stock and falls back to expired stock only when needed | Owner instruction |
| 2026-11-02 | 2.3 | **Final owner decision:** D-10 and INV-12 superseded by a hard expiry block in Domain/Application on every sale path, with no override or permission; INV-13 restricts FEFO to non-expired stock; INV-14 defaults returns to quarantine and keeps unsafe returns/voids non-sellable; D-17 records the EPTTS boundary without integration | Owner instruction |
| 2026-11-03 | 2.4 | Clock-injected expiry (INV-13), sellable/physical separation (INV-15/16), restock inspection permission (INV-14), receipt/adjustment guard and atomic quarantine/write-off (INV-17), destruction analysis only (INV-18, ADR-0009) | Owner instruction |
| 2026-11-12 | 2.5 | CLK-02 closed: one injected clock supplies every persisted timestamp, business date, document-number period, backup stamp and business-day UI default through the unit-of-work clock scope; no new schema, permission or accounting policy | Owner instruction (competitive upgrade phase 4) |
| 2026-11-12 | 3.0 | **Schema v2:** physical stocktake tables, blind counting, review-then-post workflow with atomic conflict refusal, variance values independent of WAC/COGS, stocktake permissions, and a verified forward-only v1→v2 migration (ADR-0016). §10.9, §11.4, §12 and §16 updated; physical inventory removed from the deferred list | Owner instruction (competitive upgrade phase 5A) |
| 2026-11-13 | 3.1 | **Stocktake desktop UI (Phase 5B):** RTL sessions list with filters, scope-confirmed creation, blind counting screen, review/recount/attempt history, conflict screen, atomic posting confirmation, cancellation with reason and permission-aware CSV. Barcode scans select a single batch or open an explicit multi-batch choice; scanning never records a quantity and POS routing is unchanged. The v1→v2 final integrity check is proven to run before COMMIT | Owner instruction (competitive upgrade phase 5B) |
| — | — | Implementation (P0 onward) | **Pending explicit approval** |

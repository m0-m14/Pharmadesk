# PharmaDesk — Quality and Test Plan

| Field | Value |
|---|---|
| Document | `docs/qa/test-plan.md` |
| Version | 1.2 |
| Date | 2026-10-23 |
| Status | P1-A/P1-B baseline tests exist; the remaining phase plan is planned. Results are reported only after each executed verification run. |
| Owner | Project owner (solo developer) |
| Related | `docs/ARCHITECTURE.md`, `docs/OPEN_DECISIONS.md` |

> Rule: a test is "passing" only when it has actually been executed and the output is recorded.
> No result may be inferred, estimated or written in advance.

---

## 1. Objectives

1. Protect money and stock correctness above all else.
2. Prove that a crash, power loss or failed write cannot corrupt posted data.
3. Prove that backups can actually be restored, not merely created.
4. Keep regression risk low for a solo-maintained codebase.
5. Provide objective exit criteria for every implementation phase.

## 2. Scope

**Covered:** domain rules, persistence, transactions, migrations, imports, backup/restore, permissions,
audit, printing logic (format and content, not physical output), reports reconciliation, packaging
smoke, performance budgets.

**Not covered by automated tests:** physical printer output quality, scanner behaviour, real pharmacy
staff usability, regulatory compliance. These require manual verification and are tracked separately.

---

## 3. Test levels

| Level | Purpose | Tools | Location |
|---|---|---|---|
| Unit | Domain invariants, money/quantity math, FEFO ordering, pricing, rounding, receivables and credit limits | `pytest`, `hypothesis` | `tests/unit/` |
| Integration | Repositories, UoW, atomic posting, migrations, backup/restore, import commit | `pytest`, temporary SQLite files | `tests/integration/` |
| Contract | Ports implemented by adapters (printer, backup, import) behave per protocol | `pytest` | `tests/integration/adapters/` |
| UI smoke | Screens construct, RTL direction, required fields, no logic in widgets | `pytest-qt` | `tests/ui/` |
| Fault injection | Kill process mid-transaction; verify rollback and recovery | `pytest`, helper subprocess | `tests/crash/` |
| Manual hardware | Printer, scanner, barcode labels, cash drawer if any | Checklist | Manual |
| Packaging | Install, upgrade, rollback, first run, uninstall | Manual script | Phase P9 |

## 4. Test environments

- **Local dev:** Windows 11, CPython 3.12 x64, venv at `D:\سيستم الصيدليه\.venv`, temporary SQLite
  databases under `D:\سيستم الصيدليه\.tmp`. **Every file created during development stays inside the
  project folder** (D-16): nothing on `C:`, nothing elsewhere on `D:`. `TMP`, `TEMP`, `PIP_CACHE_DIR`
  and `PYTHONPYCACHEPREFIX` are redirected inside the project before any command runs (OD-28).
- **Fixture databases:** versioned SQLite files representing each released schema, stored inside the
  project as test fixtures (small, synthetic, no customer data).
- **Clean-room:** a fresh Windows user profile used in P9 to validate paths, permissions and first run;
  the application resolves its data root from installer configuration (OD-01), not from the development
  folder.
- **Pilot pharmacy:** read-only observation of real workflows with a signed-off test script; no
  synthetic data mixed into real records.

## 5. Test data policy

- Synthetic data only. No real customer, patient, prescription or supplier data in tests or fixtures.
- Generators produce realistic Arabic product names, EAN-13 barcodes with valid check digits, and
  batch/expiry distributions.
- Any captured production database used for debugging must be anonymized and never committed.
- Arabic text fixtures include: mixed Arabic/Latin, long names, diacritics, Arabic-Indic digits,
  right-to-left punctuation, and zero-width characters.

---

## 6. Phase test matrix

| Phase | Mandatory automated coverage | Exit gate |
|---|---|---|
| P0 | Config/path resolution, D-only path policy, interpreter guard, logging redaction, smoke boot | `pytest` green, `ruff` clean, `mypy` clean |
| P1 | Money/quantity property tests, exact SQLite `TypeDecorator` round-trips, UoW commit/rollback, migration up/down on fixtures, sequences, audit chain | 100 % of INV-01…INV-20 have at least one test |
| P2 | Login, lockout, RBAC matrix, backup→verify→restore round-trip, startup recovery, restore confirmation | Restore drill passes on a 100 MB synthetic database |
| P3 | Import parsing/validation/duplicates/preview/commit idempotency, error export golden file | 20 000-row fixture: 0 unhandled exceptions, dry run writes nothing |
| P4 | Purchase posting atomicity, batch creation, FEFO property tests, hard expiry block on all sale paths, WAC calculation, negative-stock default block, audited override and shortage settlement, adjustment reversal | Ledger reconciliation passes after every scenario |
| P5 | Cash sale posting, split payments, rounding totals, reprint identity, shift open/close math, printing failure isolation | Posting ≤ 150 ms at 20 000 products |
| P6 | Credit sale without cash movement, partial payment, collection and allocation, statement, aging, credit return, bad-debt write-off, credit-limit enforcement | Customer balance equals ledger; unpaid credit absent from cash and shift totals |
| P7 | Return to original batch, expired return quarantine, void reversal, credit-note-before-refund, expense cash effect | All reversals reconcile to zero net effect |
| P8 | Report totals vs ledger, date-range boundaries, business-date handling, export contents | Zero unexplained differences |
| P9 | Crash injection, upgrade/rollback drill, AV/packaging smoke, 30-day soak | Zero data loss; documented drill evidence |

---

## 7. Critical scenarios (must exist as named tests)

### 7.1 Money and pricing

- `value_object_type_decorators` — in-memory SQLite coverage for exact integer units, matching
  `Money`/`Quantity` reconstruction, nullable columns, signed-64-bit boundaries, and invalid bind/result
  values. Implemented in P1-B; it does not create a user database.

- `money_round_half_up_boundaries` — 0.005, 0.015, 1.005, negative adjustments.
- `invoice_total_equals_sum_of_lines` — randomized baskets including discounts and per-unit decimals.
- `unit_price_scale_preserved` — tablet cost 0.3750 EGP stored and retrieved exactly.
- `no_float_in_money_paths` — static check plus runtime type assertions in debug mode.

### 7.2 Posting atomicity and idempotency
- `sale_post_rolls_back_on_line_failure` — forced failure after header insert leaves no rows.
- `sale_post_same_uid_is_idempotent` — second call returns the original document, no duplicate stock.
- `double_click_post_creates_one_sale`.
- `sequence_not_reused_after_rollback` — gap tolerated, no duplicate numbers.
- `crash_mid_post_leaves_no_partial_document` — subprocess killed at a defined savepoint.

### 7.3 Stock and batches
- `fefo_orders_by_expiry_then_received_at_then_id`.
- `fefo_splits_across_batches` — correct quantities and allocations recorded.
- `expired_batch_never_allocated`.
- `sale_allowed_on_expiry_day_and_blocked_next_day` — includes month/year-only expiry normalised to month end.
- `admin_permission_and_negative_stock_cannot_override_expiry`.
- `sale_blocked_when_insufficient_stock` — Arabic message contains available and requested values.
- `stock_never_negative_without_override_under_concurrent_attempts`.
- `batch_on_hand_equals_sum_of_movements_after_each_scenario`.
- `near_expiry_warning_at_90_days` — boundary values 89/90/91.
- `return_restores_original_batch`.
- `default_return_does_not_reenter_sellable_stock`.
- `return_of_expired_batch_goes_to_quarantine`.
- `void_of_expired_batch_stays_quarantined`.
- `writeoff_posts_negative_movement_with_reason`.

### 7.4 Purchasing and costing
- `purchase_post_creates_batches_and_payable_atomically`.
- `wac_recalculated_on_receipt` — including zero-quantity and zero-cost edge cases.
- `historical_cost_not_rewritten_after_price_change`.
- `purchase_return_reduces_batch_and_supplier_balance`.
- `supplier_balance_equals_invoices_minus_payments_minus_returns`.

### 7.5 Cash and shifts
- `shift_expected_cash_formula`.
- `shift_variance_recorded_not_hidden`.
- `sale_requires_open_shift` (when the setting is enabled).
- `refund_creates_cash_out_movement`.
- `expense_reduces_expected_cash`.
- `z_report_totals_reconcile_with_documents`.

### 7.6 Backup, restore, migrations
- `backup_manifest_matches_database` — hash, counts, schema version.
- `backup_verified_by_reopening_read_only`.
- `restore_requires_explicit_confirmation` and auto-creates a pre-restore backup.
- `restore_rejects_corrupt_or_wrong_install_archive` with a clear message.
- `migration_up_then_down_on_fixture` for every revision.
- `app_refuses_newer_schema` and shows the required version.
- `failed_migration_leaves_database_unchanged` (pre-migration backup exists).

### 7.7 Import
- `dry_run_writes_no_products_or_stock`.
- `duplicate_barcode_within_file_flags_all_rows`.
- `existing_product_never_overwritten_without_policy`.
- `opening_stock_without_batch_is_error`.
- `invalid_date_and_quantity_produce_row_errors`.
- `arabic_indic_digits_normalized`.
- `e13_checksum_warning_not_error`.
- `commit_resumes_after_simulated_crash_without_duplicates`.
- `error_report_export_matches_staged_rows` (golden file).

### 7.8 Security and audit
- `rbac_denies_each_protected_use_case` — parameterized over the permission matrix.
- `permission_enforced_in_service_not_only_ui`.
- `audit_entry_written_for_every_mutation`.
- `audit_chain_detects_tampering`.
- `sensitive_action_requires_reason`.
- `password_hash_uses_argon2id_and_rehashes_on_login`.
- `logs_contain_no_passwords_or_secrets`.

### 7.9 UI (smoke only)
- `main_window_is_rtl` — `Qt.RightToLeft` layout direction.
- `all_screens_construct_with_empty_database`.
- `no_sql_or_pricing_imports_in_ui_package` — import-graph check.
- `barcode_entry_flow_adds_item` — simulated keystrokes.
- `arabic_labels_render_without_missing_glyphs` — font availability check.

### 7.10 Path policy (D-16 development, OD-01 installed)

Development confinement:
- `tests_create_no_files_outside_project_folder` — filesystem watch during a full test run; fails on any
  write to `C:` or to a path outside `D:\سيستم الصيدليه`.
- `dev_script_redirects_pip_temp_and_pycache` — asserts `TMP`, `TEMP`, `PIP_CACHE_DIR`,
  `PYTHONPYCACHEPREFIX` all point inside the project.
- `dev_runtime_uses_devdata_folder` — local runs write to `.devdata\`, never to a customer path.

Installed-build behaviour:
- `data_root_comes_from_configuration` — no hardcoded drive or developer path anywhere in `src/`.
- `app_refuses_network_unc_and_sync_folders` — clear Arabic error, no write attempted.
- `app_accepts_any_fixed_local_volume` — `C:`, `D:` or another fixed disk chosen at install.
- `uninstall_never_deletes_data_directory` (executed in P9).

### 7.11 Credit sales and receivables
- `credit_sale_requires_customer`.
- `credit_sale_creates_no_cash_for_unpaid_amount` — cash movements and shift expected cover the down payment only.
- `credit_sale_ledger_debits_total_and_credits_down_payment`.
- `paid_total_never_exceeds_total` and `due_total_equals_total_minus_paid`.
- `credit_limit_blocks_when_exceeded` and `credit_limit_override_requires_permission_and_reason`.
- `collection_increases_cash_and_reduces_balance`.
- `collection_allocation_fifo_by_default`.
- `manual_allocation_cannot_exceed_payment_or_invoice_due`.
- `overpayment_becomes_customer_advance` (policy OD-29).
- `statement_running_balance_matches_ledger`.
- `aging_buckets_reconcile_to_customer_balance`.
- `credit_return_reduces_receivable_before_any_refund`.
- `writeoff_requires_permission_reason_and_audit`.
- `void_credit_sale_reverses_ledger_and_stock_together`.

### 7.12 Negative-stock override
- `negative_stock_blocked_by_default`.
- `override_requires_permission_and_non_empty_reason`.
- `override_records_user_time_product_requested_available_shortage`.
- `override_posts_shortage_batch_and_audit_entry`.
- `expired_batch_never_allocated_even_with_override`.
- `override_refused_when_product_has_no_cost_history`.
- `next_receipt_settles_shortage_before_positive_stock`.
- `shortage_settlement_records_cost_variance_without_rewriting_sale_cost`.
- `shortage_report_reconciles_to_overrides`.

---

## 8. Property-based testing (hypothesis)

| Property | Example generator | Assertion |
|---|---|---|
| Money arithmetic | Random `Decimal` values at 4 dp | Round-trip through DB integer equals original |
| Invoice totals | Random baskets with discounts | `total == subtotal - discounts + tax + rounding_adj` |
| FEFO ordering | Random batch sets with ties | Output is a total order matching the policy |
| Allocation | Random stock vs demanded quantity | Allocated ≤ available and exactly demanded or error |
| Ledger consistency | Random movement sequences | Cached on-hand == sum of movements |
| Receivables ledger | Random credit sales, payments and returns | `balance == debit - credit`; `paid_total <= total`; allocation never exceeds invoice due |
| Import validation | Random malformed rows | Always a row-level result, never an unhandled exception |

---

## 9. Fault injection

Method: run a posting scenario in a subprocess that is terminated (`TerminateProcess`) at
instrumented points — before commit, during commit, after commit but before print, during migration,
during backup, and during import commit.

Expected results:
1. No partially written document is visible after restart.
2. A committed document is intact and reproducible.
3. Startup detects an interrupted import/migration and offers a safe path.
4. `PRAGMA quick_check` passes or the app refuses to start with a recovery instruction.
5. No duplicate documents or movements appear after recovery.

---

## 10. Backup and restore drills

- **Drill A (weekly in development):** create a 100 MB synthetic backup under
  `D:\سيستم الصيدليه\.devdata\backups` → verify → restore to a new path inside `.devdata\` → compare
  table counts, last document numbers and a hash of a sample of rows.
- **Drill B (before each release):** restore the oldest supported schema backup into the new version,
  run migrations, verify integrity and reports.
- **Drill C (P9):** simulate failed update → reinstall previous version → restore pre-update backup →
  confirm zero loss and identical totals.
- Drills are recorded in `docs/qa/drill-log.md` when executed (file created at that time, not now).

---

## 11. Hardware and manual verification checklist

| Check | Method | Pass condition |
|---|---|---|
| Receipt printing, Arabic | Print sample receipt on `XP-80C` and `POS-80` | Arabic letters joined and legible; no boxes or reversed text |
| Receipt width and margins | 80 mm paper | No clipping; totals aligned |
| Barcode scanner | Keyboard-wedge scan of EAN-13 | Adds correct product and unit |
| Scanner with Arabic keyboard layout | Scan while layout is Arabic | Characters arrive as digits, not letters |
| PDF/XPS fallback | Print to PDF | Layout preserved |
| Large receipt | 40-line sale | Pagination acceptable; totals on final page |
| Cash drawer (if installed) | Open on sale | Documented as optional |
| Antivirus | Installer scan and first run | No blocked files or false positives |
| First-run on clean Windows | New user profile | Correct paths and permissions |

---

## 12. Performance benchmarks

Measured with `pytest-benchmark` or a small timing harness, recorded on the reference machine.

| Benchmark | Dataset | Budget |
|---|---|---|
| Product search (name prefix, Arabic) | 20 000 products | ≤ 100 ms |
| Barcode lookup | 20 000 products | ≤ 20 ms |
| Sale post (3 lines) | 20 000 products, 5 000 sales | ≤ 150 ms |
| Daily sales report | 12 months / 50 000 sales | ≤ 2 s |
| Import commit | 20 000 rows | ≤ 60 s |
| Backup | 100 MB database | ≤ 5 s |
| Startup | 20 000 products | ≤ 3 s |

Regressions above 20 % of a recorded baseline block a release until explained.

---

## 13. Planned commands (not yet available)

Documented for Phase P0; nothing exists to run today. All commands run from the project folder with the
environment redirected so that every created file stays inside `D:\سيستم الصيدليه` (D-16, OD-28):

```
$env:TMP="D:\سيستم الصيدليه\.tmp"; $env:TEMP=$env:TMP
$env:PIP_CACHE_DIR="D:\سيستم الصيدليه\.cache\pip"
$env:PYTHONPYCACHEPREFIX="D:\سيستم الصيدليه\.cache\pycache"
py -3.12 -m venv "D:\سيستم الصيدليه\.venv"
& "D:\سيستم الصيدليه\.venv\Scripts\python.exe" -m pytest
& "D:\سيستم الصيدليه\.venv\Scripts\python.exe" -m pytest -m "not slow"
& "D:\سيستم الصيدليه\.venv\Scripts\python.exe" -m pytest tests/crash
& "D:\سيستم الصيدليه\.venv\Scripts\python.exe" -m ruff check .
& "D:\سيستم الصيدليه\.venv\Scripts\python.exe" -m mypy src
```

---

## 14. Entry and exit criteria

**Entry to implementation phase:** architecture approved, open decisions affecting the phase resolved
or explicitly deferred, fixtures strategy agreed.

**Exit from each phase:** all phase tests executed and recorded; no open severity-1/2 defect; ledger
reconciliation clean; backup verified; documentation updated; no known data-loss path.

**Definition of done for a feature:** unit + integration tests, audit entry, permission check,
Arabic error messages, documentation in the glossary if new terminology was introduced, and a manual
smoke test on the real workstation.

---

## 15. Defect severity

| Severity | Definition | Handling |
|---|---|---|
| S1 | Data loss, money/stock corruption, security breach, restore failure | Blocks release; fix immediately |
| S2 | Wrong totals, wrong allocation, permission bypass, misleading report | Blocks release |
| S3 | Broken workflow with a workaround | Fix before release when feasible |
| S4 | Cosmetic or text issue | Batch into the next update |

---

## 16. Reporting template

```
Test run: <date/time>  |  Version: <app version>  |  Schema: <version>
Command: <exact command>
Result: <passed/failed counts>
Failures: <test name> — <expected> — <actual> — <log path>
Environment: Windows <build>, Python <version>, DB fixture <name>
Evidence: <paths to logs, screenshots, drill output>
```

---

## 17. Open items affecting testing

- `OD-01` installed data/backup root — restore drills on an installed build must target the approved
  customer path; it is configuration-driven and does not affect development (D-16).
- `OD-02` receipt content — golden-file tests for receipts cannot be finalized before the format is
  approved.
- `OD-03` tax model — totals tests will be parameterized, but expected tax output cannot be fixed.
- `OD-08` printer Arabic capability — determines whether raster printing is mandatory.
- `OD-21` accountant sign-off on WAC and rounding — may change expected values in costing tests.
- `OD-29` credit-limit and overpayment policy — limit and advance expectations stay parameterized.
- `OD-30` shortage cost-variance accounting — may change expected costing and COGS output.
- `OD-31` bad-debt write-off approval — audit and attachment expectations may change.
- `OD-28` toolchain location — decided: venv, caches and temp stay inside the project; the interpreter
  is read from `C:` without creating files.

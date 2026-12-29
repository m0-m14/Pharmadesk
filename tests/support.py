"""Helpers that build realistic catalogue, stock, customer and shift data."""

from __future__ import annotations

import hashlib
import sqlite3
import zipfile
from pathlib import Path

from pharmadesk.application.catalog_keys import CatalogKeyring
from pharmadesk.application.catalog_package import sign_package
from pharmadesk.application.dto import ProductInput, PurchaseLineInput, UnitInput
from pharmadesk.application.permissions import Actor
from pharmadesk.application.update_keys import UpdateKeyring
from pharmadesk.application.update_package import sign_manifest
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain import ed25519
from pharmadesk.domain.app_update import (
    UPDATE_MANIFEST_NAME,
    AppUpdateManifest,
    UpdateFileEntry,
    manifest_to_payload,
)
from pharmadesk.domain.barcode import ean13_check_digit
from pharmadesk.domain.catalog_package import (
    CatalogDrug,
    CatalogIngredient,
    CatalogManufacturer,
    CatalogPackage,
    CatalogUnit,
)
from pharmadesk.domain.drug import parse_strength
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.session import local_today_iso


def make_ean13(body: str) -> str:
    assert len(body) == 12
    return body + ean13_check_digit(body)


def add_supplier(app: AppContainer, actor: Actor, name: str = "شركة الأدوية") -> int:
    return app.purchasing.create_supplier(actor, name=name, phone="01000000000", address="القاهرة")


def add_product(
    app: AppContainer,
    actor: Actor,
    *,
    name: str = "باراسيتامول 500 مجم",
    barcode: str = "123456",
    price: str = "25.00",
    unit_name: str = "علبة",
    min_stock: str = "5",
    tax_category: str = "exempt",
) -> int:
    units = (
        UnitInput(
            name_ar=unit_name,
            factor_to_base=Quantity("1"),
            retail_price=Money(price),
            barcode=barcode,
            is_default_sale=True,
            is_default_purchase=True,
        ),
    )
    return app.catalog.create_product(
        actor,
        ProductInput(
            name_ar=name,
            scientific_name="Paracetamol",
            form="أقراص",
            strength="500 مجم",
            base_unit_name=unit_name,
            min_stock=Quantity(min_stock),
            retail_price=Money(price),
            units=units,
            tax_category=tax_category,
        ),
    )


def stock_in(
    app: AppContainer,
    actor: Actor,
    product_id: int,
    *,
    qty: str = "100",
    batch_no: str = "B-001",
    expiry_date: str = "2030-12-31",
    cost: str = "10.00",
    supplier_id: int | None = None,
) -> int:
    supplier = supplier_id or add_supplier(app, actor)
    detail = app.catalog.get_product(product_id, actor=actor)
    unit = next(unit for unit in detail.units if unit.is_default_sale)
    return app.purchasing.create_purchase(
        actor,
        supplier_id=supplier,
        invoice_date=local_today_iso(app.clock),
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=unit.id,
                qty_units=Quantity(qty),
                unit_cost=Money(cost),
                batch_no=batch_no,
                expiry_date=expiry_date,
            )
        ],
        auto_post=True,
    )


def add_customer(
    app: AppContainer,
    actor: Actor,
    *,
    name: str = "عميل نقدي آجل",
    credit_limit: str | None = "5000",
) -> int:
    return app.customers.create_customer(
        actor,
        name=name,
        phone="01111111111",
        credit_limit=Money(credit_limit) if credit_limit is not None else None,
    )


def open_shift(app: AppContainer, actor: Actor, opening_float: str = "500") -> int:
    return app.cash.open_shift(actor, opening_float=Money(opening_float))


def cashier(app: AppContainer, admin: Actor) -> Actor:
    app.auth.create_user(
        admin,
        username="cashier1",
        full_name="كاشير أول",
        password="StrongPass1",
        role_code="CASHIER",
    )
    temporary = app.auth.authenticate("cashier1", "StrongPass1")
    return app.auth.change_own_password(temporary, "StrongPass1", "StrongPass2")


def user_with_role(
    app: AppContainer,
    admin: Actor,
    *,
    username: str,
    role_code: str,
    full_name: str = "",
    password: str = "StrongPass1",
) -> Actor:
    """Create a user with ``role_code`` and return a fully authenticated actor."""
    app.auth.create_user(
        admin,
        username=username,
        full_name=full_name or username,
        password=password,
        role_code=role_code,
    )
    temporary = app.auth.authenticate(username, password)
    return app.auth.change_own_password(temporary, password, "StrongPass2")


def drop_catalog_sync_schema(connection: sqlite3.Connection) -> None:
    """Remove the v11 catalogue-sync columns, indexes and tables.

    Used only by migration tests that build older-schema fixtures from a fresh
    database.  The caller must already have disabled foreign-key enforcement.
    """
    connection.execute("DROP INDEX IF EXISTS ux_manufacturers_catalog_key")
    connection.execute("DROP INDEX IF EXISTS ux_products_catalog_global_code")
    connection.execute("DROP TABLE IF EXISTS catalog_applied_packages")
    connection.execute("DROP TABLE IF EXISTS catalog_state")
    removals = {
        "manufacturers": ("catalog_key", "catalog_source", "catalog_sequence"),
        "products": (
            "catalog_global_code",
            "catalog_source",
            "catalog_sequence",
            "trade_status",
        ),
        "product_units": ("catalog_source",),
        "barcodes": ("catalog_source",),
        "product_ingredients": ("catalog_source",),
        "product_price_history": ("source", "catalog_sequence"),
    }
    for table, columns in removals.items():
        existing = {
            str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for column in columns:
            if column in existing:
                connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


def drop_tax_split_schema(connection: sqlite3.Connection) -> None:
    """Remove v12 tax/split-payment columns for pre-migration test fixtures.

    The caller must already have disabled foreign-key enforcement.  This
    restores the exact v11 table shapes so the v11 -> v12 migration can be
    exercised from a fresh database as well as from a real v11 file.
    """
    connection.execute("DROP INDEX IF EXISTS ix_payments_sale_return_id")
    removals = {
        "products": ("tax_category",),
        "sale_items": ("tax_category", "tax_rate_bp"),
        "sales": ("taxable_total",),
        "sale_returns": ("tax_total",),
        "sale_return_items": ("tax_amount",),
    }
    if "sale_return_id" in {
        str(row[1]) for row in connection.execute("PRAGMA table_info(payments)").fetchall()
    }:
        # SQLite refuses to DROP a column that is part of a foreign-key
        # definition, so rebuild ``payments`` with its exact v11 shape.
        connection.execute(
            """
            CREATE TABLE payments__v11 (
                id INTEGER NOT NULL,
                uid VARCHAR(26) NOT NULL,
                direction VARCHAR(10) NOT NULL,
                method VARCHAR(20) NOT NULL,
                amount INTEGER NOT NULL,
                tendered INTEGER NOT NULL,
                change_amount INTEGER NOT NULL,
                reference VARCHAR(80) NOT NULL,
                sale_id INTEGER,
                shift_id INTEGER NOT NULL,
                ts VARCHAR(32) NOT NULL,
                user_id INTEGER NOT NULL,
                CONSTRAINT pk_payments PRIMARY KEY (id),
                CONSTRAINT uq_payments_uid UNIQUE (uid),
                CONSTRAINT fk_payments_sale_id_sales FOREIGN KEY(sale_id) REFERENCES sales (id),
                CONSTRAINT fk_payments_shift_id_shifts FOREIGN KEY(shift_id) REFERENCES shifts (id),
                CONSTRAINT fk_payments_user_id_users FOREIGN KEY(user_id) REFERENCES users (id)
            )
            """
        )
        connection.execute(
            "INSERT INTO payments__v11 "
            "(id, uid, direction, method, amount, tendered, change_amount, reference, "
            "sale_id, shift_id, ts, user_id) "
            "SELECT id, uid, direction, method, amount, tendered, change_amount, reference, "
            "sale_id, shift_id, ts, user_id FROM payments"
        )
        connection.execute("DROP TABLE payments")
        connection.execute("ALTER TABLE payments__v11 RENAME TO payments")
    for table, columns in removals.items():
        existing = {
            str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for column in columns:
            if column in existing:
                connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


def drop_return_reversal_schema(connection: sqlite3.Connection) -> None:
    """Remove the v10 return-reversal columns for pre-migration test fixtures.

    SQLite refuses to drop a column that participates in a table-level foreign
    key, so the two return tables are rebuilt with their exact v9 shape.  The
    caller must already have disabled foreign-key enforcement.
    """
    drop_tax_split_schema(connection)
    drop_catalog_sync_schema(connection)
    connection.execute("DROP INDEX IF EXISTS ix_sale_returns_status")
    connection.execute("DROP INDEX IF EXISTS ix_purchase_returns_status")
    if "reversed_by" not in {
        str(row[1]) for row in connection.execute("PRAGMA table_info(sale_returns)")
    }:
        return
    connection.execute(
        """
        CREATE TABLE sale_returns__v9 (
            id INTEGER NOT NULL,
            uid VARCHAR(26) NOT NULL,
            doc_no VARCHAR(40) NOT NULL,
            sale_id INTEGER NOT NULL,
            ts VARCHAR(32) NOT NULL,
            business_date VARCHAR(10) NOT NULL,
            total INTEGER NOT NULL,
            refund_mode VARCHAR(20) NOT NULL,
            refund_amount INTEGER NOT NULL,
            reason TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            shift_id INTEGER,
            status VARCHAR(20) NOT NULL,
            CONSTRAINT pk_sale_returns PRIMARY KEY (id),
            CONSTRAINT uq_sale_returns_uid UNIQUE (uid),
            CONSTRAINT uq_sale_returns_doc_no UNIQUE (doc_no),
            CONSTRAINT fk_sale_returns_sale_id_sales
                FOREIGN KEY(sale_id) REFERENCES sales (id),
            CONSTRAINT fk_sale_returns_user_id_users
                FOREIGN KEY(user_id) REFERENCES users (id),
            CONSTRAINT fk_sale_returns_shift_id_shifts
                FOREIGN KEY(shift_id) REFERENCES shifts (id)
        )
        """
    )
    connection.execute(
        "INSERT INTO sale_returns__v9 "
        "(id, uid, doc_no, sale_id, ts, business_date, total, refund_mode, "
        "refund_amount, reason, user_id, shift_id, status) "
        "SELECT id, uid, doc_no, sale_id, ts, business_date, total, refund_mode, "
        "refund_amount, reason, user_id, shift_id, status FROM sale_returns"
    )
    connection.execute("DROP TABLE sale_returns")
    connection.execute("ALTER TABLE sale_returns__v9 RENAME TO sale_returns")
    connection.execute("CREATE INDEX ix_sale_returns_sale_id ON sale_returns (sale_id)")

    connection.execute(
        """
        CREATE TABLE purchase_returns__v9 (
            id INTEGER NOT NULL,
            uid VARCHAR(26) NOT NULL,
            doc_no VARCHAR(40) NOT NULL,
            invoice_id INTEGER NOT NULL,
            supplier_id INTEGER NOT NULL,
            ts VARCHAR(32) NOT NULL,
            total INTEGER NOT NULL,
            reason TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            status VARCHAR(20) NOT NULL,
            CONSTRAINT pk_purchase_returns PRIMARY KEY (id),
            CONSTRAINT uq_purchase_returns_uid UNIQUE (uid),
            CONSTRAINT uq_purchase_returns_doc_no UNIQUE (doc_no),
            CONSTRAINT fk_purchase_returns_invoice_id_purchase_invoices
                FOREIGN KEY(invoice_id) REFERENCES purchase_invoices (id),
            CONSTRAINT fk_purchase_returns_supplier_id_suppliers
                FOREIGN KEY(supplier_id) REFERENCES suppliers (id),
            CONSTRAINT fk_purchase_returns_user_id_users
                FOREIGN KEY(user_id) REFERENCES users (id)
        )
        """
    )
    connection.execute(
        "INSERT INTO purchase_returns__v9 "
        "(id, uid, doc_no, invoice_id, supplier_id, ts, total, reason, user_id, status) "
        "SELECT id, uid, doc_no, invoice_id, supplier_id, ts, total, reason, user_id, status "
        "FROM purchase_returns"
    )
    connection.execute("DROP TABLE purchase_returns")
    connection.execute("ALTER TABLE purchase_returns__v9 RENAME TO purchase_returns")
    connection.execute(
        "CREATE INDEX ix_purchase_returns_invoice_id ON purchase_returns (invoice_id)"
    )


# ---------------------------------------------------------------- catalogue sync
CATALOG_KEY_ID = "catalog-2026"
CATALOG_SEED = bytes(range(1, 33))
CATALOG_PUBLIC_KEY = ed25519.public_key_from_seed(CATALOG_SEED)


def catalog_barcode(n: int = 1) -> str:
    """Return a deterministic valid EAN-13 for package tests (1..9999)."""
    return make_ean13(f"62800000{n:04d}")


def catalog_keyring(
    extra: dict[str, bytes] | None = None,
) -> CatalogKeyring:
    keys: dict[str, bytes] = {CATALOG_KEY_ID: CATALOG_PUBLIC_KEY}
    if extra:
        keys.update(extra)
    return CatalogKeyring.from_mapping(keys)


def catalog_unit(
    name_ar: str = "علبة",
    *,
    factor_to_base: str = "1",
    retail_price: str = "25.00",
    is_default_sale: bool = False,
    is_default_purchase: bool = False,
    barcodes: tuple[str, ...] = (),
) -> CatalogUnit:
    return CatalogUnit(
        name_ar=name_ar,
        factor_to_base=Quantity(factor_to_base),
        retail_price=Money(retail_price),
        is_default_sale=is_default_sale,
        is_default_purchase=is_default_purchase,
        barcodes=tuple(barcodes),
    )


def catalog_manufacturer(
    code: str = "MFR-001",
    *,
    name: str = "الشركة المتحدة للأدوية",
    country: str = "مصر",
) -> CatalogManufacturer:
    return CatalogManufacturer(code=code, name=name, country=country)


def catalog_ingredient(name: str = "باراسيتامول", strength: str = "500 mg") -> CatalogIngredient:
    return CatalogIngredient(name=name, strength=parse_strength(strength))


def catalog_drug(
    global_code: str = "PC-001",
    *,
    name_ar: str = "باراسيتامول 500 مجم",
    manufacturer_code: str = "MFR-001",
    trade_status: str = "active",
    base_unit_name: str = "علبة",
    units: tuple[CatalogUnit, ...] | None = None,
    ingredients: tuple[CatalogIngredient, ...] | None = None,
    name_en: str = "Paracetamol",
    scientific_name: str = "Paracetamol",
    form: str = "أقراص",
    strength: str = "500 mg",
    route: str = "فموي",
    pack_size: str = "20 قرصًا",
    atc_code: str = "N02BE01",
    registration_no: str = "REG-001",
    storage_conditions: str = "أقل من 30°م",
    is_prescription: bool = False,
) -> CatalogDrug:
    if units is None:
        units = (
            catalog_unit(
                "علبة",
                factor_to_base="1",
                retail_price="25.00",
                is_default_sale=True,
                is_default_purchase=True,
                barcodes=(catalog_barcode(1),),
            ),
        )
    if ingredients is None:
        ingredients = (catalog_ingredient(),)
    return CatalogDrug(
        global_code=global_code,
        name_ar=name_ar,
        name_en=name_en,
        scientific_name=scientific_name,
        form=form,
        strength=strength,
        route=route,
        pack_size=pack_size,
        atc_code=atc_code,
        registration_no=registration_no,
        storage_conditions=storage_conditions,
        is_prescription=is_prescription,
        trade_status=trade_status,
        manufacturer_code=manufacturer_code,
        base_unit_name=base_unit_name,
        units=tuple(units),
        ingredients=tuple(ingredients),
    )


def catalog_package(
    sequence: int = 1,
    *,
    package_id: str | None = None,
    created_at: str = "2026-12-26T10:00:00Z",
    manufacturers: tuple[CatalogManufacturer, ...] | None = None,
    drugs: tuple[CatalogDrug, ...] | None = None,
    skipped_global_codes: tuple[str, ...] = (),
) -> CatalogPackage:
    if package_id is None:
        package_id = f"pkg-{sequence:03d}"
    if manufacturers is None:
        manufacturers = (catalog_manufacturer(),)
    if drugs is None:
        drugs = (catalog_drug(),)
    return CatalogPackage(
        package_id=package_id,
        sequence=sequence,
        created_at=created_at,
        manufacturers=tuple(manufacturers),
        drugs=tuple(drugs),
        skipped_global_codes=tuple(skipped_global_codes),
    )


def signed_catalog_package(
    package: CatalogPackage | None = None,
    *,
    key_id: str = CATALOG_KEY_ID,
    seed: bytes = CATALOG_SEED,
) -> bytes:
    return sign_package(package or catalog_package(), key_id=key_id, seed=seed)


# --------------------------------------------------------------- app updates
UPDATE_KEY_ID = "update-2026"
UPDATE_SEED = bytes(range(101, 133))
UPDATE_PUBLIC_KEY = ed25519.public_key_from_seed(UPDATE_SEED)
DEFAULT_UPDATE_FILES: dict[str, bytes] = {
    "PharmaDesk.exe": b"MZ-pharmadesk-new-version",
    "PharmaDeskUpdater.exe": b"MZ-pharmadesk-updater-helper",
    "_internal/app/data.txt": b"new application payload",
}


def update_keyring(extra: dict[str, str | bytes] | None = None) -> UpdateKeyring:
    keys: dict[str, str | bytes] = {UPDATE_KEY_ID: UPDATE_PUBLIC_KEY}
    if extra:
        keys.update(extra)
    return UpdateKeyring.from_mapping(keys)


def update_manifest_bytes(
    files: dict[str, bytes] | None = None,
    *,
    version: str = "0.2.0",
    release_date: str = "2026-12-29",
    release_notes: str = "إصلاحات وتحسينات للإصدار الجديد",
    key_id: str = UPDATE_KEY_ID,
    seed: bytes = UPDATE_SEED,
) -> bytes:
    """Return signed manifest bytes for ``files`` (defaults to test executables)."""
    active = dict(DEFAULT_UPDATE_FILES if files is None else files)
    manifest = AppUpdateManifest(
        version=version,
        release_date=release_date,
        release_notes=release_notes,
        files=tuple(
            UpdateFileEntry(
                path=path,
                sha256=hashlib.sha256(data).hexdigest(),
                size=len(data),
            )
            for path, data in sorted(active.items())
        ),
    )
    # Round-trip through manifest_to_payload so the helper signs canonical data.
    manifest_to_payload(manifest)
    return sign_manifest(manifest, key_id=key_id, seed=seed)


def write_update_zip(path: Path, entries: list[tuple[str, bytes]]) -> Path:
    """Write a raw ZIP archive from ``(arcname, data)`` entries."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return path


def signed_update_package(
    path: Path,
    *,
    files: dict[str, bytes] | None = None,
    version: str = "0.2.0",
    release_date: str = "2026-12-29",
    release_notes: str = "إصلاحات وتحسينات للإصدار الجديد",
    key_id: str = UPDATE_KEY_ID,
    seed: bytes = UPDATE_SEED,
    manifest_bytes: bytes | None = None,
    omit: tuple[str, ...] = (),
    extra_entries: tuple[tuple[str, bytes], ...] = (),
) -> Path:
    """Build a complete signed update ZIP (or a deliberately malformed variant)."""
    active = dict(DEFAULT_UPDATE_FILES if files is None else files)
    manifest = manifest_bytes
    if manifest is None:
        manifest = update_manifest_bytes(
            active,
            version=version,
            release_date=release_date,
            release_notes=release_notes,
            key_id=key_id,
            seed=seed,
        )
    entries: list[tuple[str, bytes]] = [(UPDATE_MANIFEST_NAME, manifest)]
    entries.extend(
        (name, data) for name, data in active.items() if name not in omit
    )
    entries.extend(extra_entries)
    return write_update_zip(path, entries)

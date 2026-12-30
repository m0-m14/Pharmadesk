"""SQLAlchemy 2.0 schema for the first commercial release.

Money and quantity columns use the exact integer ``TypeDecorator`` adapters.
Dates and timestamps are stored as ISO-8601 text (UTC timestamps, local business
dates) so lexical ordering and reporting remain stable across SQLite versions.
Posted documents and ledgers are append-only by policy; only draft headers may
be deleted.
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import fold_search_text
from pharmadesk.infrastructure.persistence.types import MoneyType, QuantityType

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class AppMeta(Base):
    __tablename__ = "app_meta"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Sequence(Base):
    __tablename__ = "sequences"

    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    period: Mapped[str] = mapped_column(String(10), primary_key=True)
    last_value: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Role(Base):
    __tablename__ = "roles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    name_ar: Mapped[str] = mapped_column(String(120), nullable=False)
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class Permission(Base):
    __tablename__ = "permissions"

    code: Mapped[str] = mapped_column(String(80), primary_key=True)
    name_ar: Mapped[str] = mapped_column(String(160), nullable=False)


class RolePermission(Base):
    __tablename__ = "role_permissions"

    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"), primary_key=True)
    permission_id: Mapped[str] = mapped_column(ForeignKey("permissions.code"), primary_key=True)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    username: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    full_name: Mapped[str] = mapped_column(String(160), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_login_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(60), nullable=False)
    entity_uid: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    before_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    after_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    prev_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    chain_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class BackupLog(Base):
    __tablename__ = "backup_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="manual")
    app_version: Mapped[str] = mapped_column(String(20), nullable=False, default="0.1.0")
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    verified_at: Mapped[str | None] = mapped_column(String(32), nullable=True)


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name_ar: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class Manufacturer(Base):
    __tablename__ = "manufacturers"
    __table_args__ = (
        Index(
            "ux_manufacturers_catalog_key",
            "catalog_key",
            unique=True,
            sqlite_where=text("catalog_key IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False, unique=True)
    country: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    catalog_key: Mapped[str | None] = mapped_column(String(80), nullable=True)
    catalog_source: Mapped[str] = mapped_column(String(20), nullable=False, default="local")
    catalog_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        Index(
            "ux_products_catalog_global_code",
            "catalog_global_code",
            unique=True,
            sqlite_where=text("catalog_global_code IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    internal_code: Mapped[str | None] = mapped_column(String(60), nullable=True, unique=True)
    name_ar: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    name_en: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    scientific_name: Mapped[str] = mapped_column(
        String(200), nullable=False, default="", index=True
    )
    form: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    strength: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    manufacturer_id: Mapped[int | None] = mapped_column(
        ForeignKey("manufacturers.id"), nullable=True
    )
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"), nullable=True)
    base_unit_name: Mapped[str] = mapped_column(String(40), nullable=False, default="قرص")
    is_prescription: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    route: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    pack_size: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    atc_code: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    registration_no: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    storage_conditions: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    # Derived, read-only search keys.  They never replace the display fields;
    # they only let SQLite match folded Arabic text without recomputing nine
    # ``replace`` calls per row on every keystroke.  Maintained automatically by
    # the ORM listeners below and backfilled once by the schema migration.
    search_name_ar: Mapped[str] = mapped_column(String(240), nullable=False, default="")
    search_name_en: Mapped[str] = mapped_column(String(240), nullable=False, default="")
    search_scientific: Mapped[str] = mapped_column(String(240), nullable=False, default="")
    search_code: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    tax_category: Mapped[str] = mapped_column(String(20), nullable=False, default="exempt")
    min_stock_base: Mapped[Quantity] = mapped_column(
        QuantityType(), nullable=False, default=Quantity.zero()
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    cost_wac: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    retail_price: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    on_hand_base: Mapped[Quantity] = mapped_column(
        QuantityType(), nullable=False, default=Quantity.zero
    )
    catalog_global_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    catalog_source: Mapped[str] = mapped_column(String(20), nullable=False, default="local")
    catalog_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    trade_status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    import_job_id: Mapped[int | None] = mapped_column(ForeignKey("import_jobs.id"), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


@event.listens_for(Product, "before_insert")
@event.listens_for(Product, "before_update")
def _fill_product_search_keys(_mapper: object, _connection: object, product: Product) -> None:
    """Keep the derived search keys in sync with every ORM write path."""
    product.search_name_ar = fold_search_text(product.name_ar or "")
    product.search_name_en = fold_search_text(product.name_en or "")
    product.search_scientific = fold_search_text(product.scientific_name or "")
    product.search_code = fold_search_text(product.internal_code or "")


class ProductUnit(Base):
    __tablename__ = "product_units"
    __table_args__ = (UniqueConstraint("product_id", "name_ar"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False, index=True)
    name_ar: Mapped[str] = mapped_column(String(60), nullable=False)
    factor_to_base: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    retail_price: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    is_default_sale: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_default_purchase: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    catalog_source: Mapped[str] = mapped_column(String(20), nullable=False, default="local")


class ProductIngredient(Base):
    """One active ingredient with an exact strength for a product.

    Strength is stored as a scaled integer (three decimals) so comparisons are
    exact.  ``per_quantity``/``per_unit`` describe volume-based concentrations
    such as ``250 mg/5 ml``; those rows are stored but never auto-matched.
    """

    __tablename__ = "product_ingredients"
    __table_args__ = (
        UniqueConstraint("product_id", "normalized_name", "strength_value", "strength_unit"),
        Index("ix_product_ingredients_normalized", "normalized_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(160), nullable=False)
    strength_value: Mapped[int] = mapped_column(Integer, nullable=False)
    strength_unit: Mapped[str] = mapped_column(String(16), nullable=False)
    per_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    per_unit: Mapped[str | None] = mapped_column(String(16), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    catalog_source: Mapped[str] = mapped_column(String(20), nullable=False, default="local")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class Barcode(Base):
    __tablename__ = "barcodes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    barcode: Mapped[str] = mapped_column(String(128), nullable=False, unique=True, index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False, index=True)
    unit_id: Mapped[int] = mapped_column(ForeignKey("product_units.id"), nullable=False, index=True)
    symbology: Mapped[str] = mapped_column(String(30), nullable=False, default="INTERNAL")
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    catalog_source: Mapped[str] = mapped_column(String(20), nullable=False, default="local")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class ProductPriceHistory(Base):
    __tablename__ = "product_price_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False, index=True)
    unit_id: Mapped[int | None] = mapped_column(ForeignKey("product_units.id"), nullable=True)
    old_price: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    new_price: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    changed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    changed_at: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="manual")
    catalog_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Batch(Base):
    __tablename__ = "batches"
    __table_args__ = (
        UniqueConstraint("product_id", "batch_no", "expiry_date"),
        CheckConstraint(
            "qty_on_hand_base >= 0 OR status = 'shortage'", name="nonnegative_or_shortage"
        ),
        Index("ix_batches_fefo", "product_id", "status", "expiry_date", "received_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False, index=True)
    batch_no: Mapped[str] = mapped_column(String(80), nullable=False)
    expiry_date: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)
    received_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"), nullable=True)
    purchase_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("purchase_items.id"), nullable=True
    )
    unit_cost_base: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    qty_received_base: Mapped[Quantity] = mapped_column(
        QuantityType(), nullable=False, default=Quantity.zero
    )
    qty_on_hand_base: Mapped[Quantity] = mapped_column(
        QuantityType(), nullable=False, default=Quantity.zero
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", index=True)
    location: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class StockMovement(Base):
    __tablename__ = "stock_movements"
    __table_args__ = (Index("ix_movements_product_ts", "product_id", "ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    ts: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    business_date: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False, index=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("batches.id"), nullable=False, index=True)
    qty_delta_base: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    unit_cost_base: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    movement_type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    ref_type: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    ref_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    shift_id: Mapped[int | None] = mapped_column(ForeignKey("shifts.id"), nullable=True)


class NegativeStockOverride(Base):
    __tablename__ = "negative_stock_overrides"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    sale_item_id: Mapped[int | None] = mapped_column(ForeignKey("sale_items.id"), nullable=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False)
    requested_qty_base: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    available_qty_base: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    shortage_qty_base: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    ts: Mapped[str] = mapped_column(String(32), nullable=False)


class StocktakeSession(Base):
    """One physical stocktake: a frozen snapshot followed by counting and posting.

    Status flow is ``counting -> review -> posted`` with ``cancelled`` as the only
    exit before posting.  Posted sessions are never edited or deleted.
    """

    __tablename__ = "stocktake_sessions"
    __table_args__ = (Index("ix_stocktake_sessions_status_date", "status", "business_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    doc_no: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="counting")
    scope_type: Mapped[str] = mapped_column(String(20), nullable=False, default="all")
    scope_value: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    is_blind: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    business_date: Mapped[str] = mapped_column(String(10), nullable=False)
    snapshot_at: Mapped[str] = mapped_column(String(32), nullable=False)
    snapshot_movement_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    started_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    reviewed_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reviewed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    posted_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    posted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    cancelled_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cancelled_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    cancel_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class StocktakeLine(Base):
    """One batch inside a session, with its frozen expected quantity.

    ``counted_qty_base`` is the latest count; every attempt is appended to
    :class:`StocktakeCount` so a re-count never erases the earlier value.
    """

    __tablename__ = "stocktake_lines"
    __table_args__ = (
        UniqueConstraint("session_id", "batch_id", name="uq_stocktake_lines_session_batch"),
        Index("ix_stocktake_lines_session", "session_id"),
        Index("ix_stocktake_lines_product", "product_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("stocktake_sessions.id"), nullable=False)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False)
    batch_id: Mapped[int] = mapped_column(ForeignKey("batches.id"), nullable=False)
    expected_qty_base: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    counted_qty_base: Mapped[Quantity | None] = mapped_column(QuantityType(), nullable=True)
    variance_qty_base: Mapped[Quantity | None] = mapped_column(QuantityType(), nullable=True)
    unit_cost_base: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    variance_value: Mapped[Money | None] = mapped_column(MoneyType(), nullable=True)
    reason_code: Mapped[str | None] = mapped_column(String(30), nullable=True)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    counted_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    counted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class StocktakeCount(Base):
    """Append-only log of every count and re-count inside a session."""

    __tablename__ = "stocktake_counts"
    __table_args__ = (
        UniqueConstraint("line_id", "attempt_no", name="uq_stocktake_counts_line_attempt"),
        Index("ix_stocktake_counts_session", "session_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("stocktake_sessions.id"), nullable=False)
    line_id: Mapped[int] = mapped_column(ForeignKey("stocktake_lines.id"), nullable=False)
    batch_id: Mapped[int] = mapped_column(ForeignKey("batches.id"), nullable=False)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    counted_qty_base: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    previous_qty_base: Mapped[Quantity | None] = mapped_column(QuantityType(), nullable=True)
    counted_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    counted_at: Mapped[str] = mapped_column(String(32), nullable=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")


class Supplier(Base):
    __tablename__ = "suppliers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False, unique=True, index=True)
    phone: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    address: Mapped[str] = mapped_column(Text, nullable=False, default="")
    tax_id: Mapped[str | None] = mapped_column(String(60), nullable=True)
    opening_balance: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    balance: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    lead_time_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class PurchaseInvoice(Base):
    __tablename__ = "purchase_invoices"
    __table_args__ = (
        Index(
            "ux_purchase_invoices_idempotency",
            "idempotency_key",
            unique=True,
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    doc_no: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), nullable=False, index=True)
    supplier_invoice_no: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    idempotency_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    invoice_date: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    due_date: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)
    subtotal: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    discount_total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    tax_total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    paid_total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    paid_at_purchase: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    paid_at_purchase_method: Mapped[str] = mapped_column(String(20), nullable=False, default="cash")
    paid_at_purchase_reference: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft", index=True)
    posted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    posted_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class PurchaseItem(Base):
    __tablename__ = "purchase_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    invoice_id: Mapped[int] = mapped_column(
        ForeignKey("purchase_invoices.id"), nullable=False, index=True
    )
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False, index=True)
    unit_id: Mapped[int] = mapped_column(ForeignKey("product_units.id"), nullable=False)
    factor: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    qty_units: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    qty_base: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    unit_cost_base: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    line_discount: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    line_total: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    batch_no: Mapped[str] = mapped_column(String(80), nullable=False)
    expiry_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    batch_id: Mapped[int | None] = mapped_column(ForeignKey("batches.id"), nullable=True)


class SupplierProductOffer(Base):
    """Best recorded purchase offer per (supplier, product).

    Automatic rows are merged from posted purchase invoices; manual rows are
    entered from the suppliers screen.  ``best_discount_bp`` is the highest
    observed/entered discount (1% = 100 bp), while ``lowest_unit_cost_base`` is
    the lowest effective acquisition cost per base unit.
    """

    __tablename__ = "supplier_product_offers"
    __table_args__ = (
        UniqueConstraint(
            "supplier_id",
            "product_id",
            name="uq_supplier_product_offers_supplier_product",
        ),
        CheckConstraint(
            "best_discount_bp >= 0 AND best_discount_bp <= 10000",
            name="best_discount_range",
        ),
        CheckConstraint(
            "last_discount_bp >= 0 AND last_discount_bp <= 10000",
            name="last_discount_range",
        ),
        Index("ix_supplier_product_offers_product_discount", "product_id", "best_discount_bp"),
        Index("ix_supplier_product_offers_supplier_id", "supplier_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), nullable=False)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False)
    best_discount_bp: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_discount_bp: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lowest_unit_cost_base: Mapped[Money | None] = mapped_column(MoneyType(), nullable=True)
    last_unit_cost_base: Mapped[Money | None] = mapped_column(MoneyType(), nullable=True)
    last_purchase_date: Mapped[str] = mapped_column(String(10), nullable=False, default="")
    last_purchase_invoice_id: Mapped[int | None] = mapped_column(
        ForeignKey("purchase_invoices.id"), nullable=True
    )
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="purchase")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class SupplierLedger(Base):
    __tablename__ = "supplier_ledger"
    __table_args__ = (Index("ix_supplier_ledger_supplier_ts", "supplier_id", "ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), nullable=False)
    ts: Mapped[str] = mapped_column(String(32), nullable=False)
    business_date: Mapped[str] = mapped_column(String(10), nullable=False)
    entry_type: Mapped[str] = mapped_column(String(30), nullable=False)
    debit: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    credit: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    ref_type: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    ref_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")


class SupplierPayment(Base):
    __tablename__ = "supplier_payments"
    __table_args__ = (Index("ix_supplier_payments_supplier_date", "supplier_id", "business_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), nullable=False, index=True)
    amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    method: Mapped[str] = mapped_column(String(20), nullable=False, default="cash")
    shift_id: Mapped[int | None] = mapped_column(ForeignKey("shifts.id"), nullable=True)
    business_date: Mapped[str] = mapped_column(String(10), nullable=False, default="")
    reference: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="posted", index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(120), nullable=True, unique=True)
    reversed_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reversed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    reversal_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    ts: Mapped[str] = mapped_column(String(32), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")


class SupplierPaymentAllocation(Base):
    __tablename__ = "supplier_payment_allocations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    payment_id: Mapped[int] = mapped_column(
        ForeignKey("supplier_payments.id"), nullable=False, index=True
    )
    invoice_id: Mapped[int] = mapped_column(
        ForeignKey("purchase_invoices.id"), nullable=False, index=True
    )
    amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False)


class SupplierCreditEntry(Base):
    """One traceable credit origin: payment overpayment, return excess, or legacy."""

    __tablename__ = "supplier_credit_entries"
    __table_args__ = (
        UniqueConstraint("source_type", "source_id", name="uq_supplier_credit_entries_source"),
        CheckConstraint(
            "amount > 0 AND remaining_amount >= 0 AND remaining_amount <= amount",
            name="amounts",
        ),
        Index("ix_supplier_credit_entries_supplier_status", "supplier_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), nullable=False)
    source_type: Mapped[str] = mapped_column(String(20), nullable=False)
    source_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    business_date: Mapped[str] = mapped_column(String(10), nullable=False)
    ts: Mapped[str] = mapped_column(String(32), nullable=False)
    amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    remaining_amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")


class SupplierCreditOperation(Base):
    """An immutable apply/refund operation with optional idempotency binding."""

    __tablename__ = "supplier_credit_operations"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount"),
        CheckConstraint("operation_type IN ('apply', 'refund')", name="operation_type"),
        Index(
            "ux_supplier_credit_operations_idempotency",
            "idempotency_key",
            unique=True,
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_supplier_credit_operations_supplier_date", "supplier_id", "business_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), nullable=False)
    operation_type: Mapped[str] = mapped_column(String(20), nullable=False)
    amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    business_date: Mapped[str] = mapped_column(String(10), nullable=False)
    ts: Mapped[str] = mapped_column(String(32), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    invoice_id: Mapped[int | None] = mapped_column(
        ForeignKey("purchase_invoices.id"), nullable=True
    )
    cash_movement_id: Mapped[int | None] = mapped_column(
        ForeignKey("cash_movements.id"), nullable=True
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    reference: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")


class SupplierCreditAllocation(Base):
    """How one operation consumed a credit entry, optionally against an invoice."""

    __tablename__ = "supplier_credit_allocations"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount"),
        Index("ix_supplier_credit_allocations_operation_id", "operation_id"),
        Index("ix_supplier_credit_allocations_entry_id", "entry_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    operation_id: Mapped[int] = mapped_column(
        ForeignKey("supplier_credit_operations.id"), nullable=False
    )
    entry_id: Mapped[int] = mapped_column(ForeignKey("supplier_credit_entries.id"), nullable=False)
    invoice_id: Mapped[int | None] = mapped_column(
        ForeignKey("purchase_invoices.id"), nullable=True
    )
    amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False)


class PurchaseReturn(Base):
    __tablename__ = "purchase_returns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    doc_no: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    invoice_id: Mapped[int] = mapped_column(
        ForeignKey("purchase_invoices.id"), nullable=False, index=True
    )
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), nullable=False)
    ts: Mapped[str] = mapped_column(String(32), nullable=False)
    total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="posted", index=True)
    reversed_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reversed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    reversal_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")


class PurchaseReturnItem(Base):
    __tablename__ = "purchase_return_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    return_id: Mapped[int] = mapped_column(
        ForeignKey("purchase_returns.id"), nullable=False, index=True
    )
    purchase_item_id: Mapped[int] = mapped_column(ForeignKey("purchase_items.id"), nullable=False)
    batch_id: Mapped[int] = mapped_column(ForeignKey("batches.id"), nullable=False)
    qty_base: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    unit_cost_base: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    total: Mapped[Money] = mapped_column(MoneyType(), nullable=False)


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    code: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    name_ar: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    phone: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    phone2: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    address: Mapped[str] = mapped_column(Text, nullable=False, default="")
    credit_limit: Mapped[Money | None] = mapped_column(MoneyType(), nullable=True)
    opening_balance: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    balance: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class CustomerLedger(Base):
    __tablename__ = "customer_ledger"
    __table_args__ = (Index("ix_customer_ledger_customer_ts", "customer_id", "ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), nullable=False)
    ts: Mapped[str] = mapped_column(String(32), nullable=False)
    business_date: Mapped[str] = mapped_column(String(10), nullable=False)
    entry_type: Mapped[str] = mapped_column(String(30), nullable=False)
    debit: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    credit: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    ref_type: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    ref_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")


class CreditTransaction(Base):
    """Customer accounts-receivable movement linked to the ledger and audit log.

    Each row mirrors exactly one ``customer_ledger`` entry.  New movements carry
    the ``audit_log.id`` of the operation that created them so the receivable
    history stays traceable to the tamper-evident audit trail.
    """

    __tablename__ = "credit_transactions"
    __table_args__ = (
        Index("ix_credit_transactions_customer_ts", "customer_id", "ts"),
        Index("ix_credit_transactions_audit_log_id", "audit_log_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), nullable=False)
    ledger_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("customer_ledger.id"), nullable=True, unique=True
    )
    audit_log_id: Mapped[int | None] = mapped_column(
        ForeignKey("audit_log.id"), nullable=True
    )
    ts: Mapped[str] = mapped_column(String(32), nullable=False)
    business_date: Mapped[str] = mapped_column(String(10), nullable=False)
    transaction_type: Mapped[str] = mapped_column(String(30), nullable=False)
    debit: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    credit: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    balance_after: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    ref_type: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    ref_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")


class Sale(Base):
    __tablename__ = "sales"
    __table_args__ = (Index("ix_sales_business_date_status", "business_date", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    doc_no: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    business_date: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    cashier_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    shift_id: Mapped[int] = mapped_column(ForeignKey("shifts.id"), nullable=False, index=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"), nullable=True)
    type: Mapped[str] = mapped_column(String(10), nullable=False, default="cash")
    subtotal: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    line_discount_total: Mapped[Money] = mapped_column(
        MoneyType(), nullable=False, default=Money.zero
    )
    invoice_discount: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    tax_total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    taxable_total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    rounding_adj: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    paid_total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    due_total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    payment_status: Mapped[str] = mapped_column(String(20), nullable=False, default="paid")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="posted", index=True)
    void_of_uid: Mapped[str | None] = mapped_column(String(26), nullable=True)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class SaleItem(Base):
    __tablename__ = "sale_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sale_id: Mapped[int] = mapped_column(ForeignKey("sales.id"), nullable=False, index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False, index=True)
    unit_id: Mapped[int] = mapped_column(ForeignKey("product_units.id"), nullable=False)
    factor: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    qty_units: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    qty_base: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    unit_price: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    unit_cost_wac: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    line_discount: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    line_tax: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    tax_category: Mapped[str] = mapped_column(String(20), nullable=False, default="exempt")
    tax_rate_bp: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    line_total: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    cost_total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)


class SaleItemBatch(Base):
    __tablename__ = "sale_item_batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sale_item_id: Mapped[int] = mapped_column(
        ForeignKey("sale_items.id"), nullable=False, index=True
    )
    batch_id: Mapped[int] = mapped_column(ForeignKey("batches.id"), nullable=False, index=True)
    qty_base: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    unit_cost_base: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    direction: Mapped[str] = mapped_column(String(10), nullable=False, default="in")
    method: Mapped[str] = mapped_column(String(20), nullable=False, default="cash")
    amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    tendered: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    change_amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    reference: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    sale_id: Mapped[int | None] = mapped_column(ForeignKey("sales.id"), nullable=True)
    sale_return_id: Mapped[int | None] = mapped_column(
        ForeignKey("sale_returns.id"), nullable=True, index=True
    )
    shift_id: Mapped[int] = mapped_column(ForeignKey("shifts.id"), nullable=False)
    ts: Mapped[str] = mapped_column(String(32), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)


class CustomerPayment(Base):
    __tablename__ = "customer_payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), nullable=False, index=True)
    amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    method: Mapped[str] = mapped_column(String(20), nullable=False, default="cash")
    shift_id: Mapped[int] = mapped_column(ForeignKey("shifts.id"), nullable=False)
    ts: Mapped[str] = mapped_column(String(32), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")


class CustomerPaymentAllocation(Base):
    __tablename__ = "customer_payment_allocations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    payment_id: Mapped[int] = mapped_column(
        ForeignKey("customer_payments.id"), nullable=False, index=True
    )
    sale_id: Mapped[int] = mapped_column(ForeignKey("sales.id"), nullable=False, index=True)
    amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False)


class SaleReturn(Base):
    __tablename__ = "sale_returns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    doc_no: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    sale_id: Mapped[int] = mapped_column(ForeignKey("sales.id"), nullable=False, index=True)
    ts: Mapped[str] = mapped_column(String(32), nullable=False)
    business_date: Mapped[str] = mapped_column(String(10), nullable=False)
    total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    tax_total: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    refund_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="cash")
    refund_amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    shift_id: Mapped[int | None] = mapped_column(ForeignKey("shifts.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="posted", index=True)
    reversed_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reversed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    reversal_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")


class SaleReturnItem(Base):
    __tablename__ = "sale_return_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    return_id: Mapped[int] = mapped_column(
        ForeignKey("sale_returns.id"), nullable=False, index=True
    )
    sale_item_id: Mapped[int] = mapped_column(ForeignKey("sale_items.id"), nullable=False)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False)
    batch_id: Mapped[int] = mapped_column(ForeignKey("batches.id"), nullable=False)
    qty_base: Mapped[Quantity] = mapped_column(QuantityType(), nullable=False)
    unit_price: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    refund_amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    tax_amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    disposition: Mapped[str] = mapped_column(String(20), nullable=False, default="restock")


class Cashbox(Base):
    __tablename__ = "cashboxes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class Shift(Base):
    __tablename__ = "shifts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    cashbox_id: Mapped[int] = mapped_column(ForeignKey("cashboxes.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    business_date: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    opened_at: Mapped[str] = mapped_column(String(32), nullable=False)
    opening_float: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    closed_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    expected_cash: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    counted_cash: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    variance: Mapped[Money] = mapped_column(MoneyType(), nullable=False, default=Money.zero)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open", index=True)


class CashMovement(Base):
    __tablename__ = "cash_movements"
    __table_args__ = (Index("ix_cash_movements_shift_ts", "shift_id", "ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    shift_id: Mapped[int] = mapped_column(ForeignKey("shifts.id"), nullable=False)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    category: Mapped[str] = mapped_column(String(40), nullable=False)
    ref_type: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    ref_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    ts: Mapped[str] = mapped_column(String(32), nullable=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")


class Expense(Base):
    __tablename__ = "expenses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    category: Mapped[str] = mapped_column(String(80), nullable=False)
    amount: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    shift_id: Mapped[int] = mapped_column(ForeignKey("shifts.id"), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    ts: Mapped[str] = mapped_column(String(32), nullable=False)


class ImportJob(Base):
    __tablename__ = "import_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(26), nullable=False, unique=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    template_version: Mapped[str] = mapped_column(String(20), nullable=False, default="products_v1")
    mode: Mapped[str] = mapped_column(String(20), nullable=False, default="dry_run")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="staged")
    conflict_policy: Mapped[str] = mapped_column(String(30), nullable=False, default="skip")
    totals_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    started_at: Mapped[str] = mapped_column(String(32), nullable=False)
    finished_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    summary_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


class ImportJobRow(Base):
    __tablename__ = "import_job_rows"
    __table_args__ = (UniqueConstraint("job_id", "row_no"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("import_jobs.id"), nullable=False, index=True)
    row_no: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="valid")
    action_taken: Mapped[str] = mapped_column(String(30), nullable=False, default="")
    error_code: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    error_message_ar: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_product_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class CatalogState(Base):
    """Single-row sequence state for signed catalogue packages (id = 1)."""

    __tablename__ = "catalog_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_package_id: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    last_key_id: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    last_plan_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class CatalogAppliedPackage(Base):
    """Immutable audit of every catalogue package that was applied."""

    __tablename__ = "catalog_applied_packages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    package_id: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    key_id: Mapped[str] = mapped_column(String(80), nullable=False)
    plan_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    applied_at: Mapped[str] = mapped_column(String(32), nullable=False)
    applied_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    manufacturer_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    drug_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_product_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_product_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    summary_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")

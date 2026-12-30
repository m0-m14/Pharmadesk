"""Read models exchanged between the application layer and the UI.

The UI never sees SQLAlchemy entities, so closing a session cannot break a
screen and no widget can accidentally mutate persisted state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity


@dataclass(frozen=True, slots=True)
class ProductRow:
    id: int
    name_ar: str
    scientific_name: str
    form: str
    strength: str
    internal_code: str
    barcode: str
    retail_price: Money
    on_hand: Quantity
    min_stock: Quantity
    category: str
    manufacturer: str
    is_active: bool
    is_prescription: bool
    sellable: Quantity = field(default_factory=Quantity.zero)
    route: str = ""
    pack_size: str = ""
    atc_code: str = ""
    registration_no: str = ""
    storage_conditions: str = ""
    ingredients_summary: str = ""
    trade_status: str = "active"
    catalog_source: str = "local"
    catalog_global_code: str = ""
    catalog_sequence: int | None = None
    tax_category: str = "exempt"


@dataclass(frozen=True, slots=True)
class UnitRow:
    id: int
    name_ar: str
    factor_to_base: Quantity
    retail_price: Money
    is_default_sale: bool
    is_default_purchase: bool = False
    barcodes: tuple[str, ...] = ()
    catalog_source: str = "local"


@dataclass(frozen=True, slots=True)
class BarcodeRow:
    id: int
    barcode: str
    unit_id: int
    unit_name: str
    symbology: str
    is_primary: bool
    catalog_source: str = "local"


@dataclass(frozen=True, slots=True)
class ProductSuggestion:
    """A compact, cost-free product row for live POS search.

    Only fields a cashier needs at the counter are exposed; purchase cost is
    deliberately absent so instant search can never leak it.
    """

    product_id: int
    name_ar: str
    scientific_name: str
    form: str
    strength: str
    unit_name: str
    retail_price: Money
    sellable: Quantity
    barcode: str = ""
    is_prescription: bool = False
    ingredients_summary: str = ""


@dataclass(frozen=True, slots=True)
class IngredientRow:
    id: int
    name: str
    strength_text: str
    strength_value: str
    strength_unit: str
    per_quantity: str | None = None
    per_unit: str | None = None
    catalog_source: str = "local"


@dataclass(frozen=True, slots=True)
class AlternativeRow:
    """A catalogue-only comparison candidate, never a clinical recommendation."""

    product_id: int
    name_ar: str
    name_en: str
    scientific_name: str
    form: str
    strength: str
    pack_size: str
    manufacturer: str
    unit_name: str
    retail_price: Money
    sellable: Quantity
    barcode: str
    route: str = ""


@dataclass(frozen=True, slots=True)
class PriceHistoryRow:
    date: str
    kind: str
    reference: str
    supplier: str
    unit_name: str
    old_value: str
    new_value: str
    user_name: str = ""
    source: str = "manual"
    catalog_sequence: int | None = None


@dataclass(frozen=True, slots=True)
class ProductDetail:
    id: int
    name_ar: str
    name_en: str
    scientific_name: str
    form: str
    strength: str
    internal_code: str
    category_id: int | None
    manufacturer_id: int | None
    category: str
    manufacturer: str
    base_unit_name: str
    is_prescription: bool
    min_stock: Quantity
    retail_price: Money
    cost_wac: Money
    on_hand: Quantity
    is_active: bool
    units: tuple[UnitRow, ...]
    barcodes: tuple[BarcodeRow, ...]
    route: str = ""
    pack_size: str = ""
    atc_code: str = ""
    registration_no: str = ""
    storage_conditions: str = ""
    ingredients: tuple[IngredientRow, ...] = ()
    trade_status: str = "active"
    catalog_source: str = "local"
    catalog_global_code: str = ""
    catalog_sequence: int | None = None
    tax_category: str = "exempt"


@dataclass(frozen=True, slots=True)
class BarcodeMatch:
    product_id: int
    unit_id: int
    product_name: str
    unit_name: str
    factor: Quantity
    unit_price: Money
    barcode: str
    is_prescription: bool
    available_base: Quantity
    symbology: str
    gtin: str | None = None
    expiry_date: str | None = None
    batch_no: str | None = None
    serial: str | None = None


@dataclass(frozen=True, slots=True)
class BarcodeCheck:
    valid: bool
    message: str
    normalized: str = ""
    symbology: str = ""
    product_name: str = ""
    unit_name: str = ""


@dataclass(frozen=True, slots=True)
class IngredientInput:
    """One active ingredient; ``strength`` uses notation such as ``500 mg``."""

    name: str
    strength: str


@dataclass(frozen=True, slots=True)
class ProductInput:
    name_ar: str
    scientific_name: str = ""
    name_en: str = ""
    form: str = ""
    strength: str = ""
    internal_code: str = ""
    category_id: int | None = None
    manufacturer_id: int | None = None
    base_unit_name: str = "قرص"
    is_prescription: bool = False
    min_stock: Quantity = field(default_factory=Quantity.zero)
    retail_price: Money = field(default_factory=Money.zero)
    units: tuple[UnitInput, ...] = ()
    route: str = ""
    pack_size: str = ""
    atc_code: str = ""
    registration_no: str = ""
    storage_conditions: str = ""
    ingredients: tuple[IngredientInput, ...] = ()
    update_ingredients: bool = False
    tax_category: str = "exempt"


@dataclass(frozen=True, slots=True)
class UnitInput:
    name_ar: str
    factor_to_base: Quantity
    retail_price: Money
    barcode: str = ""
    is_default_sale: bool = False
    is_default_purchase: bool = False
    #: Optional derived sub-unit (e.g. a strip inside a box).  When set, the
    #: service derives ``factor_to_base = reference.factor / sub_unit_count``
    #: and ``retail_price = reference.retail_price / sub_unit_count``.
    derived_from_unit_id: int | None = None
    sub_unit_count: int | None = None


@dataclass(frozen=True, slots=True)
class SupplierRow:
    id: int
    name: str
    phone: str
    address: str
    balance: Money
    is_active: bool
    tax_id: str = ""
    notes: str = ""
    lead_time_days: int = 0


@dataclass(frozen=True, slots=True)
class SupplierAccount:
    id: int
    name: str
    phone: str
    address: str
    tax_id: str
    notes: str
    is_active: bool
    balance: Money
    opening_balance: Money
    total_purchases: Money
    total_paid: Money
    total_returns: Money
    credit_balance: Money
    open_invoices: int
    overdue_total: Money
    last_activity: str
    lead_time_days: int = 0
    available_credit: Money = field(default_factory=Money.zero)


@dataclass(frozen=True, slots=True)
class SupplierPaymentRow:
    id: int
    business_date: str
    ts: str
    amount: Money
    allocated_total: Money
    unallocated_total: Money
    method: str
    reference: str
    notes: str
    status: str
    user_name: str


@dataclass(frozen=True, slots=True)
class SupplierStatement:
    supplier_id: int
    supplier_name: str
    opening_balance: Money
    closing_balance: Money
    total_debit: Money
    total_credit: Money
    rows: tuple[LedgerRow, ...]


@dataclass(frozen=True, slots=True)
class SupplierAgingRow:
    supplier_id: int
    supplier_name: str
    balance: Money
    not_due: Money
    days_1_30: Money
    days_31_60: Money
    days_61_90: Money
    over_90: Money
    basis: str
    invoice_count: int


@dataclass(frozen=True, slots=True)
class CustomerRow:
    id: int
    code: str
    name_ar: str
    phone: str
    address: str
    credit_limit: Money | None
    balance: Money
    is_active: bool


@dataclass(frozen=True, slots=True)
class BatchRow:
    id: int
    product_id: int
    product_name: str
    batch_no: str
    expiry_date: str | None
    received_at: str
    qty_on_hand: Quantity
    unit_cost: Money
    status: str
    supplier_name: str
    days_to_expiry: int | None
    expired: bool = False
    sellable: bool = False


@dataclass(frozen=True, slots=True)
class MovementRow:
    id: int
    ts: str
    business_date: str
    product_name: str
    batch_no: str
    qty_delta: Quantity
    unit_cost: Money
    movement_type: str
    reference: str
    reason: str
    user_name: str


@dataclass(frozen=True, slots=True)
class OpeningBalanceResult:
    batch_id: int
    movement_id: int
    product_id: int
    product_name: str
    batch_no: str
    expiry_date: str
    quantity: Quantity
    unit_cost: Money
    cost_wac: Money


@dataclass(frozen=True, slots=True)
class QuickOpeningLineInput:
    """One scanned line of the quick stocktake/opening-balance mode."""

    product_id: int
    quantity: Quantity
    expiry_date: str
    batch_no: str = ""
    unit_cost: Money | None = None


@dataclass(frozen=True, slots=True)
class OpeningBalanceImportRow:
    row_no: int
    status: str
    identifier: str
    product_id: int | None = None
    product_name: str = ""
    batch_no: str = ""
    expiry_date: str = ""
    qty: str = ""
    cost: str = ""
    message: str = ""


@dataclass(frozen=True, slots=True)
class OpeningBalancePreview:
    rows: tuple[OpeningBalanceImportRow, ...]
    valid_count: int
    error_count: int
    created_count: int = 0


@dataclass(frozen=True, slots=True)
class SaleRow:
    id: int
    doc_no: str
    business_date: str
    customer_name: str
    cashier_name: str
    type: str
    total: Money
    paid_total: Money
    due_total: Money
    payment_status: str
    status: str


@dataclass(frozen=True, slots=True)
class SaleLineRow:
    id: int
    product_id: int
    product_name: str
    unit_name: str
    qty_units: Quantity
    qty_base: Quantity
    unit_price: Money
    line_discount: Money
    line_tax: Money
    line_total: Money
    unit_cost_wac: Money
    cost_total: Money
    returned_base: Quantity
    tax_category: str = "exempt"
    tax_rate_bp: int = 0


@dataclass(frozen=True, slots=True)
class SaleDetail:
    id: int
    doc_no: str
    uid: str
    business_date: str
    created_at: str
    customer_id: int | None
    customer_name: str
    cashier_name: str
    type: str
    subtotal: Money
    line_discount_total: Money
    invoice_discount: Money
    tax_total: Money
    rounding_adj: Money
    total: Money
    paid_total: Money
    due_total: Money
    payment_status: str
    status: str
    notes: str
    lines: tuple[SaleLineRow, ...]
    payments: tuple[tuple[str, Money], ...]
    change_amount: Money | None = None
    taxable_total: Money = field(default_factory=Money.zero)


@dataclass(frozen=True, slots=True)
class SaleReturnRow:
    id: int
    doc_no: str
    sale_id: int
    business_date: str
    ts: str
    total: Money
    refund_mode: str
    refund_amount: Money
    reason: str
    status: str
    user_name: str
    reversed_at: str | None = None
    reversal_reason: str = ""
    tax_total: Money = field(default_factory=Money.zero)


@dataclass(frozen=True, slots=True)
class PurchaseRow:
    id: int
    doc_no: str
    supplier_name: str
    supplier_invoice_no: str
    invoice_date: str
    total: Money
    paid_total: Money
    status: str
    supplier_id: int = 0
    due_date: str | None = None
    due_total: Money = field(default_factory=Money.zero)
    returned_total: Money = field(default_factory=Money.zero)
    paid_at_purchase: Money = field(default_factory=Money.zero)
    payment_status: str = "unpaid"
    return_status: str = "none"


@dataclass(frozen=True, slots=True)
class PurchaseLineRow:
    id: int
    product_id: int
    product_name: str
    unit_id: int
    unit_name: str
    qty_units: Quantity
    qty_base: Quantity
    unit_cost_base: Money
    line_discount: Money
    line_total: Money
    batch_no: str
    expiry_date: str | None


@dataclass(frozen=True, slots=True)
class PurchaseDetail:
    id: int
    doc_no: str
    uid: str
    supplier_id: int
    supplier_name: str
    supplier_invoice_no: str
    invoice_date: str
    subtotal: Money
    discount_total: Money
    tax_total: Money
    total: Money
    paid_total: Money
    status: str
    notes: str
    lines: tuple[PurchaseLineRow, ...]
    due_date: str | None = None
    paid_at_purchase: Money = field(default_factory=Money.zero)
    returned_total: Money = field(default_factory=Money.zero)
    due_total: Money = field(default_factory=Money.zero)
    payment_status: str = "unpaid"
    return_status: str = "none"


@dataclass(frozen=True, slots=True)
class PurchaseReturnRow:
    id: int
    doc_no: str
    invoice_id: int
    business_date: str
    ts: str
    total: Money
    reason: str
    status: str
    user_name: str
    reversed_at: str | None = None
    reversal_reason: str = ""


@dataclass(frozen=True, slots=True)
class PurchaseLineInput:
    product_id: int
    unit_id: int
    qty_units: Quantity
    unit_cost: Money
    batch_no: str
    expiry_date: str | None = None
    line_discount: Money = field(default_factory=Money.zero)


@dataclass(frozen=True, slots=True)
class SupplierChoice:
    """A supplier name for a filter or selector, without its financial balance."""

    id: int
    name: str


@dataclass(frozen=True, slots=True)
class SupplierOfferRow:
    """Best recorded discount/cost offer for one (supplier, product) pair.

    Cost fields are ``None`` unless the actor holds ``REPORTS_COST``.
    ``best_discount_bp`` / ``last_discount_bp`` are basis points (1% = 100).
    """

    id: int
    supplier_id: int
    supplier_name: str
    product_id: int
    product_name: str
    best_discount_bp: int
    last_discount_bp: int
    lowest_unit_cost_base: Money | None
    last_unit_cost_base: Money | None
    last_purchase_date: str
    source: str
    notes: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class SupplierOfferComparison:
    """All supplier offers for one product, sorted best discount first."""

    product_id: int
    product_name: str
    base_unit_name: str
    offers: tuple[SupplierOfferRow, ...]


@dataclass(frozen=True, slots=True)
class ReplenishmentSuggestion:
    """One product whose registered reorder level is no longer covered.

    ``suggested_qty_base`` is the exact base-unit shortfall.  Purchase invoices
    are written in purchase units, so ``suggested_qty_units`` is that shortfall
    rounded up to a whole purchase unit.  Cost fields are ``None`` unless the
    actor holds ``REPORTS_COST``; the service never returns a zero-cost mask.
    """

    product_id: int
    name: str
    scientific_name: str
    category_id: int | None
    category_name: str
    base_unit_name: str
    min_stock_base: Quantity
    sellable_base: Quantity
    expired_base: Quantity
    quarantined_base: Quantity
    open_draft_base: Quantity
    shortfall_base: Quantity
    suggested_qty_base: Quantity
    purchase_unit_id: int
    purchase_unit_name: str
    factor_to_base: Quantity
    suggested_qty_units: Quantity
    net_sold_base: Quantity | None
    avg_daily_sales: Quantity | None
    days_cover: float | None
    last_supplier_id: int | None
    last_supplier_name: str
    last_purchase_date: str | None
    unit_cost_base: Money | None
    estimated_cost: Money | None
    cost_source: str
    nearest_expiry: str | None
    days_to_expiry: int | None
    expiry_soon: bool
    history_complete: bool
    priority: str
    reason: str
    open_draft_docs: tuple[str, ...]
    lead_time_days: int = 0
    reorder_target_base: Quantity | None = None
    best_offer_supplier_id: int | None = None
    best_offer_supplier_name: str = ""
    best_offer_discount_bp: int | None = None
    best_offer_unit_cost_base: Money | None = None
    best_offer_last_date: str = ""
    best_offer_source: str = ""
    offer_count: int = 0


@dataclass(frozen=True, slots=True)
class ReplenishmentPlan:
    """Read-only planning snapshot; creating an order is a separate use case."""

    today: str
    lookback_days: int
    history_start: str | None
    history_complete: bool
    warning_days: int
    rows: tuple[ReplenishmentSuggestion, ...]
    total_count: int
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReplenishmentDraftLine:
    """A requested planning line expressed in the chosen purchase unit."""

    product_id: int
    unit_id: int
    qty_units: Quantity


@dataclass(frozen=True, slots=True)
class ReplenishmentDraftResult:
    invoice_id: int
    doc_no: str


@dataclass(frozen=True, slots=True)
class ReturnLineInput:
    sale_item_id: int
    qty_units: Quantity
    disposition: str = "quarantine"
    inspection_reference: str = ""


@dataclass(frozen=True, slots=True)
class PaymentInput:
    """One non-negative tender offered at checkout."""

    method: str
    amount: Money
    reference: str = ""


@dataclass(frozen=True, slots=True)
class LedgerRow:
    id: int
    ts: str
    business_date: str
    entry_type: str
    description: str
    debit: Money
    credit: Money
    balance: Money


@dataclass(frozen=True, slots=True)
class CustomerStatement:
    """Customer account statement with receivables summary and ledger rows."""

    customer_id: int
    customer_name: str
    phone: str
    pharmacy_name: str
    credit_limit: Money | None
    balance: Money
    total_debit: Money
    total_payments: Money
    adjustments: Money
    rows: tuple[LedgerRow, ...]


@dataclass(frozen=True, slots=True)
class CreditTransactionRow:
    """One accounts-receivable movement linked to ledger and audit trail."""

    id: int
    customer_id: int
    ledger_entry_id: int | None
    audit_log_id: int | None
    ts: str
    business_date: str
    transaction_type: str
    debit: Money
    credit: Money
    balance_after: Money
    ref_type: str
    ref_id: int | None
    user_name: str
    notes: str


@dataclass(frozen=True, slots=True)
class AgingBuckets:
    customer_id: int
    customer_name: str
    balance: Money
    current: Money
    days_31_60: Money
    days_61_90: Money
    days_91_180: Money
    days_over_180: Money


@dataclass(frozen=True, slots=True)
class ShiftRow:
    id: int
    business_date: str
    opened_at: str
    closed_at: str | None
    user_name: str
    opening_float: Money
    expected_cash: Money
    counted_cash: Money
    variance: Money
    status: str


@dataclass(frozen=True, slots=True)
class ShiftSummary:
    shift_id: int
    business_date: str
    user_name: str
    status: str
    opening_float: Money
    cash_in: Money
    cash_out: Money
    expected_cash: Money
    counted_cash: Money
    variance: Money
    sales_total: Money
    sales_count: int
    credit_total: Money
    expenses_total: Money
    tender_totals: tuple[tuple[str, Money], ...] = ()

    @property
    def tender_breakdown(self) -> tuple[tuple[str, Money], ...]:
        return self.tender_totals


@dataclass(frozen=True, slots=True)
class CashMovementRow:
    id: int
    ts: str
    direction: str
    category: str
    amount: Money
    reference: str
    notes: str
    user_name: str


@dataclass(frozen=True, slots=True)
class ExpenseRow:
    id: int
    ts: str
    category: str
    amount: Money
    note: str
    user_name: str


@dataclass(frozen=True, slots=True)
class UserRow:
    id: int
    username: str
    full_name: str
    role_code: str
    role_name: str
    is_active: bool
    last_login_at: str | None


@dataclass(frozen=True, slots=True)
class AuditRow:
    id: int
    ts: str
    username: str
    action: str
    entity_type: str
    entity_uid: str
    reason: str


@dataclass(frozen=True, slots=True)
class DashboardData:
    business_date: str
    sales_total: Money
    sales_count: int
    cash_total: Money
    credit_total: Money
    expenses_total: Money
    customer_debt: Money
    supplier_debt: Money
    low_stock_count: int
    expiring_count: int
    expired_count: int
    product_count: int
    shift_open: bool


@dataclass(frozen=True, slots=True)
class ReceiptBreakdown:
    """One receipt stream for the day, split by source and payment method."""

    source: str
    method: str
    amount: Money
    count: int


@dataclass(frozen=True, slots=True)
class CashCategoryRow:
    direction: str
    category: str
    amount: Money
    count: int


@dataclass(frozen=True, slots=True)
class DailyOperationsSummary:
    """Today's invoiced sales, collections and cashbox movement, kept separate."""

    business_date: str
    sales_total: Money
    sales_count: int
    average_invoice: Money
    cash_sales_total: Money
    cash_sales_count: int
    credit_sales_total: Money
    credit_sales_count: int
    credit_due_total: Money
    collected_total: Money
    expenses_total: Money
    returns_total: Money
    cash_in_total: Money
    cash_out_total: Money
    net_cash_total: Money
    receipts: tuple[ReceiptBreakdown, ...]
    cash_categories: tuple[CashCategoryRow, ...]
    shift_id: int | None
    shift_user: str
    shift_opened_at: str
    shift_expected_cash: Money | None


@dataclass(frozen=True, slots=True)
class StockAlertRow:
    product_id: int
    name: str
    sellable: Quantity
    min_stock: Quantity


@dataclass(frozen=True, slots=True)
class ExpiryAlertRow:
    product_id: int
    product_name: str
    batch_no: str
    expiry_date: str
    qty: Quantity
    days_left: int


@dataclass(frozen=True, slots=True)
class DormantStockRow:
    product_id: int
    name: str
    sellable: Quantity


@dataclass(frozen=True, slots=True)
class StockAlerts:
    low_stock_count: int
    out_of_stock_count: int
    expiring_count: int
    expired_count: int
    dormant_count: int
    dormant_available: bool
    dormant_note: str
    warning_days: int
    dormant_days: int
    low_stock: tuple[StockAlertRow, ...]
    out_of_stock: tuple[StockAlertRow, ...]
    expiring: tuple[ExpiryAlertRow, ...]
    expired: tuple[ExpiryAlertRow, ...]
    dormant: tuple[DormantStockRow, ...]


@dataclass(frozen=True, slots=True)
class ReorderSuggestion:
    product_id: int
    name: str
    sellable: Quantity
    min_stock: Quantity
    avg_daily_sales: Quantity
    days_cover: float | None
    suggested_qty: Quantity


@dataclass(frozen=True, slots=True)
class TopProductRow:
    product_id: int
    name: str
    qty_base: Quantity
    revenue: Money
    profit: Money | None


@dataclass(frozen=True, slots=True)
class MarginSummary:
    """Gross margin for the selected period; cost fields stay ``None`` without permission."""

    date_from: str
    date_to: str
    net_sales_after_returns: Money
    cogs_net: Money | None
    gross_profit: Money | None
    margin_percent: Decimal | None
    expenses: Money
    net_profit: Money | None
    cost_available: bool
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class OverdueCustomerRow:
    customer_id: int
    customer_name: str
    due_total: Money
    days_overdue: int


@dataclass(frozen=True, slots=True)
class AccountsWatch:
    """Receivables, payables and operational items that need a human decision."""

    customer_debt_total: Money | None
    customer_debt_count: int | None
    overdue_total: Money | None
    overdue_count: int | None
    overdue_customers: tuple[OverdueCustomerRow, ...]
    supplier_debt_total: Money | None
    supplier_debt_count: int | None
    draft_purchase_count: int | None
    open_credit_count: int | None
    open_credit_total: Money | None
    shift_open: bool
    shift_expected_cash: Money | None


@dataclass(frozen=True, slots=True)
class OperationsDashboard:
    generated_at: str
    business_date: str
    period_from: str
    period_to: str
    daily: DailyOperationsSummary
    stock: StockAlerts
    reorder: tuple[ReorderSuggestion, ...]
    reorder_note: str
    top_by_qty: tuple[TopProductRow, ...]
    top_by_value: tuple[TopProductRow, ...]
    margin: MarginSummary
    accounts: AccountsWatch
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SalesReportRow:
    business_date: str
    invoices: int
    items: int
    subtotal: Money
    discount: Money
    tax: Money
    total: Money
    returns: Money
    net_sales: Money
    cost: Money
    returns_cost: Money
    net_cost: Money
    profit: Money


@dataclass(frozen=True, slots=True)
class ProductSalesRow:
    product_id: int
    name: str
    qty_base: Quantity
    returned_qty: Quantity
    revenue: Money
    returns: Money
    cost: Money
    returns_cost: Money
    profit: Money


@dataclass(frozen=True, slots=True)
class FinancialSummary:
    """Explicit P&L components so no number is mislabelled as net profit."""

    date_from: str
    date_to: str
    gross_sales: Money
    line_discounts: Money
    invoice_discounts: Money
    net_sales: Money
    tax_total: Money
    invoice_total: Money
    returns_cash: Money
    returns_credit: Money
    returns_net: Money
    net_sales_after_returns: Money
    cogs_sales: Money
    cogs_returned: Money
    cogs_net: Money
    gross_profit: Money
    expenses: Money
    net_profit: Money | None
    collections: Money
    cost_available: bool
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StockReportRow:
    product_id: int
    name: str
    on_hand: Quantity
    min_stock: Quantity
    cost_wac: Money
    retail_price: Money
    stock_value: Money
    retail_value: Money
    sellable_on_hand: Quantity = field(default_factory=Quantity.zero)
    sellable_value: Money = field(default_factory=Money.zero)


@dataclass(frozen=True, slots=True)
class ExpiryReportRow:
    product_id: int
    product_name: str
    batch_no: str
    expiry_date: str
    qty: Quantity
    days_left: int
    unit_cost: Money
    status: str = "active"
    expired: bool = False


@dataclass(frozen=True, slots=True)
class ImportRowResult:
    row_no: int
    status: str
    name_ar: str
    barcode: str
    message: str
    action: str = ""


@dataclass(frozen=True, slots=True)
class ImportPreview:
    job_id: int
    file_name: str
    rows: tuple[ImportRowResult, ...]
    valid_count: int
    error_count: int
    duplicate_count: int
    created_count: int = 0


# --------------------------------------------------------------- stocktake
@dataclass(frozen=True, slots=True)
class StocktakeLineRow:
    """One batch inside a stocktake.

    Expected and variance fields are ``None`` while a blind session is still
    counting, so the invisibility rule lives in the service, not the UI.
    """

    id: int
    batch_id: int
    product_id: int
    product_name: str
    batch_no: str
    expiry_date: str | None
    batch_status: str
    expected_qty: Quantity | None
    counted_qty: Quantity | None
    variance_qty: Quantity | None
    unit_cost: Money | None
    variance_value: Money | None
    reason_code: str | None
    notes: str
    counted_at: str | None
    counted_by_name: str
    attempt_count: int
    expired: bool = False
    barcode: str = ""
    base_unit_name: str = ""


@dataclass(frozen=True, slots=True)
class StocktakeSessionRow:
    id: int
    doc_no: str
    status: str
    scope_type: str
    scope_value: str
    is_blind: bool
    business_date: str
    snapshot_at: str
    started_by_name: str
    line_count: int
    counted_count: int
    variance_count: int
    gain_value: Money | None
    loss_value: Money | None
    net_value: Money | None
    notes: str
    created_at: str
    posted_at: str | None = None
    cancelled_at: str | None = None
    last_activity_at: str = ""
    started_by_id: int = 0


@dataclass(frozen=True, slots=True)
class StocktakeConflictRow:
    """A batch whose balance moved after the snapshot was frozen."""

    line_id: int
    product_name: str
    batch_no: str
    expected_qty: Quantity
    current_qty: Quantity
    counted_qty: Quantity
    variance_qty: Quantity
    last_movement: str


@dataclass(frozen=True, slots=True)
class StocktakeSessionDetail:
    session: StocktakeSessionRow
    lines: tuple[StocktakeLineRow, ...]
    conflicts: tuple[StocktakeConflictRow, ...]
    expected_visible: bool
    cost_visible: bool
    attempts: tuple[StocktakeAttemptRow, ...] = ()


@dataclass(frozen=True, slots=True)
class StocktakeAttemptRow:
    """One count or re-count attempt, kept forever for review."""

    line_id: int
    batch_id: int
    product_name: str
    batch_no: str
    attempt_no: int
    counted_qty: Quantity
    previous_qty: Quantity | None
    counted_by_name: str
    counted_at: str
    notes: str


@dataclass(frozen=True, slots=True)
class StocktakeScanMatch:
    line_id: int
    batch_id: int
    batch_no: str
    expiry_date: str | None


@dataclass(frozen=True, slots=True)
class StocktakeScanTarget:
    """A scanned product inside one session; never records a count itself."""

    product_id: int
    product_name: str
    matches: tuple[StocktakeScanMatch, ...]
    selected_batch_id: int | None


@dataclass(frozen=True, slots=True)
class StocktakeCountResult:
    line_id: int
    batch_id: int
    product_name: str
    batch_no: str
    counted_qty: Quantity
    previous_qty: Quantity | None
    attempt_no: int


@dataclass(frozen=True, slots=True)
class StocktakePostResult:
    session_id: int
    doc_no: str
    movements: int
    gain_lines: int
    loss_lines: int
    gain_value: Money | None
    loss_value: Money | None
    posted_at: str


# --------------------------------------------------------------------------
# Master catalogue sync DTOs
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class CatalogSyncConflict:
    code: str
    message: str
    global_code: str = ""
    product_id: int | None = None
    product_name: str = ""


@dataclass(frozen=True, slots=True)
class CatalogSyncManufacturerPlan:
    code: str
    name: str
    country: str
    action: str  # create / update / unchanged
    manufacturer_id: int | None = None
    old_name: str = ""
    old_country: str = ""


@dataclass(frozen=True, slots=True)
class CatalogSyncUnitPlan:
    name_ar: str
    factor_to_base: Quantity
    retail_price: Money
    is_default_sale: bool
    is_default_purchase: bool
    action: str  # create / update / unchanged
    unit_id: int | None = None
    old_price: Money | None = None
    old_factor: Quantity | None = None
    price_changed: bool = False
    barcodes: tuple[str, ...] = ()
    barcodes_added: tuple[str, ...] = ()
    barcodes_removed: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CatalogSyncDrugPlan:
    global_code: str
    name_ar: str
    manufacturer_code: str
    base_unit_name: str
    trade_status: str
    action: str  # create / update / unchanged / skip / conflict
    product_id: int | None = None
    old_trade_status: str = ""
    old_name_ar: str = ""
    units: tuple[CatalogSyncUnitPlan, ...] = ()
    removed_units: tuple[str, ...] = ()
    ingredients_added: tuple[str, ...] = ()
    ingredients_removed: tuple[str, ...] = ()
    skipped: bool = False
    conflict: bool = False


@dataclass(frozen=True, slots=True)
class CatalogSyncSummary:
    manufacturers_create: int = 0
    manufacturers_update: int = 0
    manufacturers_unchanged: int = 0
    products_create: int = 0
    products_update: int = 0
    products_unchanged: int = 0
    products_skipped: int = 0
    products_conflict: int = 0
    units_create: int = 0
    units_update: int = 0
    units_unchanged: int = 0
    units_removed: int = 0
    ingredients_added: int = 0
    ingredients_removed: int = 0
    barcodes_added: int = 0
    barcodes_removed: int = 0
    price_changes: int = 0
    conflicts: int = 0


@dataclass(frozen=True, slots=True)
class CatalogSyncPreview:
    package_id: str
    sequence: int
    created_at: str
    key_id: str
    plan_hash: str
    expected_last_sequence: int
    last_sequence: int
    manufacturers: tuple[CatalogSyncManufacturerPlan, ...]
    drugs: tuple[CatalogSyncDrugPlan, ...]
    conflicts: tuple[CatalogSyncConflict, ...]
    skipped_global_codes: tuple[str, ...]
    requires_price_change: bool
    summary: CatalogSyncSummary


@dataclass(frozen=True, slots=True)
class CatalogSyncApplyResult:
    package_id: str
    sequence: int
    key_id: str
    plan_hash: str
    applied_at: str
    created_manufacturer_count: int
    updated_manufacturer_count: int
    created_product_ids: tuple[int, ...]
    updated_product_ids: tuple[int, ...]
    skipped_global_codes: tuple[str, ...]
    summary: CatalogSyncSummary


@dataclass(frozen=True, slots=True)
class CatalogAppliedPackageRow:
    id: int
    package_id: str
    sequence: int
    key_id: str
    plan_hash: str
    applied_at: str
    applied_by_name: str
    manufacturer_count: int
    drug_count: int
    created_product_count: int
    updated_product_count: int
    skipped_count: int
    summary_json: str


@dataclass(frozen=True, slots=True)
class CatalogSyncStatus:
    last_sequence: int
    last_package_id: str
    last_key_id: str
    last_plan_hash: str
    updated_at: str
    next_sequence: int
    applied_package_count: int
    keyring_key_ids: tuple[str, ...]
    online_enabled: bool = False
    online_base_url: str = ""


@dataclass(frozen=True, slots=True)
class CatalogPackageRef:
    package_id: str
    sequence: int
    key_id: str
    sha256: str
    size_bytes: int
    url: str


@dataclass(frozen=True, slots=True)
class CatalogManifest:
    latest_sequence: int
    packages: tuple[CatalogPackageRef, ...] = ()


@dataclass(frozen=True, slots=True)
class CatalogDownloadedPackage:
    ref: CatalogPackageRef
    data: bytes
    sha256: str


@dataclass(frozen=True, slots=True)
class CatalogPendingUpdate:
    """A verified online package waiting for an explicit manager apply."""

    package_id: str
    sequence: int
    key_id: str
    preview: CatalogSyncPreview
    package_path: str = ""


@dataclass(frozen=True, slots=True)
class CatalogUpdateCheckResult:
    """Outcome of one online catalogue update check (never raises to the UI)."""

    status: str
    last_sequence: int
    latest_sequence: int
    online_base_url: str = ""
    pending: tuple[CatalogPendingUpdate, ...] = ()
    applied: tuple[CatalogSyncApplyResult, ...] = ()
    message: str = ""

    @property
    def has_update(self) -> bool:
        return bool(self.pending)

    @property
    def requires_price_change(self) -> bool:
        return any(item.preview.requires_price_change for item in self.pending)


# --------------------------------------------------------------------------
# Signed manual application update DTOs
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class AppUpdatePreview:
    """A verified application update ZIP waiting for explicit confirmation."""

    current_version: str
    new_version: str
    release_date: str
    release_notes: str
    key_id: str
    package_path: str
    package_name: str
    package_size: int
    package_sha256: str
    file_count: int
    total_bytes: int
    is_same_version: bool = False


@dataclass(frozen=True, slots=True)
class AppUpdateApplyResult:
    """Result of creating the pre-update backup and launching the helper."""

    version: str
    key_id: str
    package_sha256: str
    backup_path: str
    backup_name: str
    staging_dir: str

"""Phase 6A: a full pharmacy operating day across four roles.

The scenario exercises the real application services (no mocks) in the order a
small pharmacy would use them: catalogue, purchases, supplier payments and
reversals, supplier returns, statements and aging, barcode checkout, credit,
sales returns, stock adjustments, shift close and the final reconciliation of
stock, cash, suppliers and customers.

All money is compared as :class:`Money`; every document is created through the
service layer so permissions, clock rules, audit and ledger integrity are the
same ones the UI calls.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from tests.support import (
    add_customer,
    add_supplier,
    make_ean13,
    open_shift,
    stock_in,
    user_with_role,
)

from pharmadesk.application.dto import ProductInput, PurchaseLineInput, UnitInput
from pharmadesk.application.errors import ValidationError
from pharmadesk.application.permissions import Actor, PermissionDeniedError
from pharmadesk.bootstrap.container import AppContainer
from pharmadesk.domain.barcode import BarcodeSymbology, parse_barcode
from pharmadesk.domain.money import Money
from pharmadesk.domain.quantity import Quantity
from pharmadesk.infrastructure.persistence.session import local_today_iso

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pharmadesk.ui.main_window import MainWindow

GS = "\x1d"


def _app(container: object) -> AppContainer:
    assert isinstance(container, AppContainer)
    return container


def _actor(admin: object) -> Actor:
    assert isinstance(admin, Actor)
    return admin


def _day(app: AppContainer, offset: int) -> str:
    return (app.clock.today() + timedelta(days=offset)).isoformat()


def _digits_check_digit(body: str) -> str:
    total = 0
    for index, character in enumerate(reversed(body)):
        total += int(character) * (3 if index % 2 == 0 else 1)
    return str((10 - total % 10) % 10)


def _ean8(body: str) -> str:
    assert len(body) == 7
    return body + _digits_check_digit(body)


def _upc_a(body: str) -> str:
    assert len(body) == 11
    return body + _digits_check_digit(body)


def _product(
    app: AppContainer,
    actor: Actor,
    *,
    name: str,
    base_unit: str,
    price: str,
    form: str = "",
    strength: str = "",
    scientific_name: str = "",
    min_stock: str = "0",
    extra_units: tuple[UnitInput, ...] = (),
    barcode: str = "",
) -> int:
    """Create a product with a base unit and optional larger sale units."""
    units = (
        UnitInput(
            name_ar=base_unit,
            factor_to_base=Quantity("1"),
            retail_price=Money(price),
            barcode=barcode,
            is_default_sale=True,
            is_default_purchase=True,
        ),
        *extra_units,
    )
    return app.catalog.create_product(
        actor,
        ProductInput(
            name_ar=name,
            scientific_name=scientific_name,
            form=form,
            strength=strength,
            base_unit_name=base_unit,
            min_stock=Quantity(min_stock),
            retail_price=Money(price),
            units=units,
        ),
    )


def _unit_id(app: AppContainer, actor: Actor, product_id: int, unit_name: str) -> int:
    detail = app.catalog.get_product(product_id, actor=actor)
    return next(unit.id for unit in detail.units if unit.name_ar == unit_name)


def _purchase(
    app: AppContainer,
    actor: Actor,
    supplier_id: int,
    *,
    product_id: int,
    unit_name: str,
    qty: str,
    cost: str,
    batch_no: str,
    invoice_date: str | None = None,
    expiry_date: str = "2035-12-31",
    **options: object,
) -> int:
    return app.purchasing.create_purchase(
        actor,
        supplier_id=supplier_id,
        invoice_date=invoice_date or local_today_iso(app.clock),
        items=[
            PurchaseLineInput(
                product_id=product_id,
                unit_id=_unit_id(app, actor, product_id, unit_name),
                qty_units=Quantity(qty),
                unit_cost=Money(cost),
                batch_no=batch_no,
                expiry_date=expiry_date,
            )
        ],
        **options,  # type: ignore[arg-type]
    )


def _invoice(app: AppContainer, actor: Actor, invoice_id: int):
    return app.purchasing.get_invoice(invoice_id, actor=actor)


def _balance(app: AppContainer, actor: Actor, supplier_id: int) -> Money:
    return next(
        row.balance for row in app.purchasing.list_suppliers(actor=actor) if row.id == supplier_id
    )


def _on_hand(app: AppContainer, actor: Actor, product_id: int) -> Quantity:
    return app.catalog.get_product(product_id, actor=actor).on_hand


def _cash_sale(app: AppContainer, actor: Actor, codes: list[str], *, tendered: str) -> int:
    cart = app.pos.new_cart()
    for code in codes:
        app.pos.scan(actor, cart, code, Quantity("1"))
    return app.sales.post_sale(actor, cart, payment_type="cash", tendered=Money(tendered)).sale_id


# ---------------------------------------------------------------- symbologies
def test_all_supported_symbologies_checkout_through_pos(container: object, admin: object) -> None:
    """EAN-13, EAN-8, UPC-A, Code 128 and GS1 DataMatrix reach the POS cart."""
    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner)
    open_shift(app, owner, opening_float="500")

    gtin13 = make_ean13("622356789012")
    # The printed pack keeps the EAN-13; the DataMatrix carries a GTIN-14 (one
    # leading zero) plus expiry, batch and serial, FNC1-separated.
    gs1_raw = f"010{gtin13}1728123110LOT-D3{GS}21SER-D3"
    cases = [
        ("EAN-13", make_ean13("622100000001"), make_ean13("622100000001"), BarcodeSymbology.EAN13),
        ("EAN-8", _ean8("6223000"), _ean8("6223000"), BarcodeSymbology.EAN8),
        ("UPC-A", _upc_a("62220000001"), _upc_a("62220000001"), BarcodeSymbology.UPCA),
        ("Code 128", "AMOX-SYR-60", "AMOX-SYR-60", BarcodeSymbology.CODE128),
        ("GS1 DataMatrix", gs1_raw, gtin13, BarcodeSymbology.GS1_DATAMATRIX),
    ]
    expected_totals = {
        "EAN-13": Money("12.50"),
        "EAN-8": Money("8.00"),
        "UPC-A": Money("20.00"),
        "Code 128": Money("45.00"),
        "GS1 DataMatrix": Money("3.50"),
    }
    products: dict[str, int] = {}
    for label, code, registered, symbology in cases:
        parsed = parse_barcode(code)
        assert parsed.symbology is symbology, label
        product_id = _product(
            app,
            owner,
            name=f"صنف {label}",
            base_unit="علبة",
            price=str(expected_totals[label].amount),
            barcode=registered,
        )
        stock_in(app, owner, product_id, qty="10", cost="5.00", supplier_id=supplier_id)
        products[label] = product_id

        cart = app.pos.new_cart()
        outcome = app.pos.scan(owner, cart, code, Quantity("1"))
        assert outcome.added is True
        assert outcome.line_total == expected_totals[label]
        if symbology is BarcodeSymbology.GS1_DATAMATRIX:
            assert outcome.gs1_batch == "LOT-D3"
            assert outcome.gs1_expiry == "2028-12-31"
        sale = app.sales.post_sale(owner, cart, payment_type="cash", tendered=Money("100"))
        assert sale.total == expected_totals[label]
        assert _on_hand(app, owner, products[label]) == Quantity("9")

    # The same cart path handles one sale that contains every symbology at once.
    cart = app.pos.new_cart()
    for _label, code, _registered, _symbology in cases:
        app.pos.scan(owner, cart, code, Quantity("1"))
    combined = app.sales.post_sale(owner, cart, payment_type="cash", tendered=Money("200"))
    assert combined.total == sum(expected_totals.values(), Money.zero())
    for product_id in products.values():
        assert _on_hand(app, owner, product_id) == Quantity("8")


def test_full_pharmacy_operation_day_scenario(container: object, admin: object) -> None:
    """The 24-step operating day; every step is asserted in order."""
    app = _app(container)
    owner = _actor(admin)
    today = local_today_iso(app.clock)

    # (1) Four roles exist and their permissions differ as designed.
    pharmacist = user_with_role(app, owner, username="pharm-6a", role_code="PHARMACIST")
    cashier = user_with_role(app, owner, username="cash-6a", role_code="CASHIER")
    storekeeper = user_with_role(app, owner, username="store-6a", role_code="STOREKEEPER")
    assert pharmacist.can("purchases.post") and pharmacist.can("suppliers.payment.create")
    assert cashier.can("sales.create") and not cashier.can("purchases.post")
    assert storekeeper.can("purchases.post") and not storekeeper.can("suppliers.payment.create")
    with pytest.raises(PermissionDeniedError):
        app.purchasing.create_supplier(cashier, name="محاولة كاشير")

    # (2) A cash supplier payment needs an open shift; the cashier opens one.
    supplier_a = add_supplier(app, owner, name="شركة النيل للأدوية")
    with pytest.raises(ValidationError, match="افتح وردية"):
        app.purchasing.pay_supplier(
            owner, supplier_id=supplier_a, amount=Money("10.00"), method="cash"
        )
    shift_id = open_shift(app, cashier, opening_float="1000")
    assert app.cash.shift_summary(shift_id, actor=owner).opening_float == Money("1000")

    # (3) Catalogue: different forms, strengths, sizes, multiple units and a
    # product registered with deliberately missing optional data.
    ean13 = make_ean13("622100000001")
    upc = _upc_a("62220000001")
    paracetamol = _product(
        app,
        owner,
        name="باراسيتامول",
        form="أقراص",
        strength="500 مجم",
        scientific_name="Paracetamol",
        base_unit="قرص",
        price="2.00",
        min_stock="50",
        barcode=ean13,
        extra_units=(
            UnitInput(
                name_ar="شريط",
                factor_to_base=Quantity("10"),
                retail_price=Money("18.00"),
                is_default_purchase=True,
            ),
            UnitInput(
                name_ar="علبة",
                factor_to_base=Quantity("200"),
                retail_price=Money("320.00"),
            ),
        ),
    )
    syrup = _product(
        app,
        owner,
        name="أموكسيسيلين شراب",
        form="شراب",
        strength="250 مجم / 5 مل",
        scientific_name="Amoxicillin",
        base_unit="زجاجة 60 مل",
        price="45.00",
        barcode="AMOX-SYR-60",
    )
    vitamin_d = _product(
        app,
        owner,
        name="فيتامين د3",
        form="كبسولات",
        strength="5000 وحدة",
        base_unit="كبسولة",
        price="3.50",
        barcode=make_ean13("622356789012"),
    )
    ointment = _product(
        app,
        owner,
        name="مرهم موضعي",
        base_unit="أنبوب",
        price="12.00",
        barcode="900001",
    )
    eye_drops = _product(
        app,
        owner,
        name="قطرة عين تيمولول",
        form="قطرة",
        strength="0.5%",
        base_unit="زجاجة 5 مل",
        price="18.00",
        barcode=_ean8("6223000"),
    )
    detail = app.catalog.get_product(ointment, actor=owner)
    assert detail.form == "" and detail.strength == "" and detail.scientific_name == ""
    assert [unit.name_ar for unit in app.catalog.get_product(paracetamol, actor=owner).units] == [
        "قرص",
        "شريط",
        "علبة",
    ]
    assert eye_drops != syrup

    # (4) One product may carry several barcodes; all five symbologies parse.
    unit_id = _unit_id(app, owner, paracetamol, "قرص")
    app.catalog.add_barcode(owner, product_id=paracetamol, unit_id=unit_id, code=upc)
    app.catalog.add_barcode(owner, product_id=paracetamol, unit_id=unit_id, code="900002")
    for code, symbology in (
        (ean13, BarcodeSymbology.EAN13),
        (upc, BarcodeSymbology.UPCA),
        ("900002", BarcodeSymbology.INTERNAL),
        ("AMOX-SYR-60", BarcodeSymbology.CODE128),
        (
            f"010{make_ean13('622356789012')}1728123110LOT-D3{GS}21SER-D3",
            BarcodeSymbology.GS1_DATAMATRIX,
        ),
        (_ean8("6223000"), BarcodeSymbology.EAN8),
    ):
        assert parse_barcode(code).symbology is symbology
    assert app.catalog.find_by_barcode(upc, actor=owner).product_id == paracetamol

    # (5) Credit purchase with header discount, due date and supplier invoice no.
    invoice_a1 = _purchase(
        app,
        storekeeper,
        supplier_a,
        product_id=paracetamol,
        unit_name="شريط",
        qty="20",
        cost="14.00",
        batch_no="PCM-001",
        invoice_date=_day(app, -10),
        discount_total=Money("20.00"),
        due_date=_day(app, 15),
        supplier_invoice_no="NILE-1001",
        notes="توريد أول",
    )
    a1 = _invoice(app, owner, invoice_a1)
    assert a1.subtotal == Money("280.00")
    assert a1.discount_total == Money("20.00")
    assert a1.total == Money("260.00")
    assert a1.due_total == Money("260.00")
    assert a1.payment_status == "unpaid"
    assert a1.due_date == _day(app, 15)
    assert a1.supplier_invoice_no == "NILE-1001"
    assert _on_hand(app, owner, paracetamol) == Quantity("200")

    # (6) Purchase paid partly at purchase: the cash leaves the drawer now.
    invoice_a2 = _purchase(
        app,
        pharmacist,
        supplier_a,
        product_id=syrup,
        unit_name="زجاجة 60 مل",
        qty="10",
        cost="30.00",
        batch_no="AMX-001",
        due_date=_day(app, 7),
        paid_at_purchase=Money("100.00"),
        payment_method="cash",
        payment_reference="CASH-DESK",
    )
    a2 = _invoice(app, owner, invoice_a2)
    assert a2.total == Money("300.00")
    assert a2.paid_at_purchase == Money("100.00")
    assert a2.paid_total == Money("100.00")
    assert a2.due_total == Money("200.00")
    assert a2.payment_status == "partial"
    supplier_payments = app.purchasing.list_supplier_payments(supplier_a, actor=owner)
    assert len(supplier_payments) == 1
    assert supplier_payments[0].method == "cash"
    assert supplier_payments[0].reference == "CASH-DESK"
    cash_deposits = [
        row
        for row in app.cash.list_movements(actor=owner, shift_id=shift_id)
        if row.category == "supplier_payment"
    ]
    assert len(cash_deposits) == 1 and cash_deposits[0].amount == Money("100.00")

    # (7) A fully paid purchase feeds the third product's stock.
    invoice_a3 = _purchase(
        app,
        pharmacist,
        supplier_a,
        product_id=vitamin_d,
        unit_name="كبسولة",
        qty="100",
        cost="2.00",
        batch_no="LOT-D3",
        expiry_date="2031-12-31",
        paid_at_purchase=Money("200.00"),
        payment_method="cash",
    )
    a3 = _invoice(app, owner, invoice_a3)
    assert a3.due_total == Money.zero() and a3.payment_status == "paid"

    # (8) Supplier totals: 760 purchased, 300 paid, 460 outstanding.
    account = app.purchasing.supplier_account(supplier_a, actor=owner)
    assert account.total_purchases == Money("760.00")
    assert account.total_paid == Money("300.00")
    assert account.balance == Money("460.00")
    assert account.open_invoices == 2

    # (9) Partial manual payment on one invoice.
    payment_partial = app.purchasing.pay_supplier(
        pharmacist,
        supplier_id=supplier_a,
        amount=Money("60.00"),
        method="transfer",
        reference="BANK-77",
        manual_allocations=[(invoice_a1, Money("60.00"))],
    )
    assert payment_partial > 0
    a1 = _invoice(app, owner, invoice_a1)
    assert a1.paid_total == Money("60.00") and a1.due_total == Money("200.00")
    assert a1.payment_status == "partial"
    assert _balance(app, owner, supplier_a) == Money("400.00")

    # (10) One payment split manually over two invoices.
    payment_split = app.purchasing.pay_supplier(
        pharmacist,
        supplier_id=supplier_a,
        amount=Money("100.00"),
        method="transfer",
        manual_allocations=[(invoice_a1, Money("70.00")), (invoice_a2, Money("30.00"))],
    )
    a1 = _invoice(app, owner, invoice_a1)
    a2 = _invoice(app, owner, invoice_a2)
    assert a1.paid_total == Money("130.00") and a1.due_total == Money("130.00")
    assert a2.paid_total == Money("130.00") and a2.due_total == Money("170.00")
    assert _balance(app, owner, supplier_a) == Money("300.00")

    # (11) Over-allocation, duplicate lines and another supplier's invoice fail.
    with pytest.raises(ValidationError, match=r"أكبر من المتبقي|المتبقي"):
        app.purchasing.pay_supplier(
            pharmacist,
            supplier_id=supplier_a,
            amount=Money("140.00"),
            method="transfer",
            manual_allocations=[(invoice_a1, Money("140.00"))],
        )
    with pytest.raises(ValidationError, match="أكثر من مرة"):
        app.purchasing.pay_supplier(
            pharmacist,
            supplier_id=supplier_a,
            amount=Money("100.00"),
            method="transfer",
            manual_allocations=[(invoice_a1, Money("50.00")), (invoice_a1, Money("50.00"))],
        )
    supplier_b = add_supplier(app, owner, name="مخازن الدلتا")
    foreign_invoice = _purchase(
        app,
        owner,
        supplier_b,
        product_id=ointment,
        unit_name="أنبوب",
        qty="10",
        cost="20.00",
        batch_no="DELTA-1",
    )
    with pytest.raises(ValidationError, match="لا تتبع هذا المورد"):
        app.purchasing.pay_supplier(
            pharmacist,
            supplier_id=supplier_a,
            amount=Money("10.00"),
            method="transfer",
            manual_allocations=[(foreign_invoice, Money("10.00"))],
        )
    assert _balance(app, owner, supplier_a) == Money("300.00")

    # (12) An unallocated payment is recorded as supplier credit, never a
    # hidden loss: the net balance falls and the payment row keeps the split.
    credit_payment = app.purchasing.pay_supplier(
        pharmacist,
        supplier_id=supplier_a,
        amount=Money("50.00"),
        method="transfer",
        reference="PREPAY-1",
        notes="دفعة مقدمة",
    )
    account = app.purchasing.supplier_account(supplier_a, actor=owner)
    assert account.balance == Money("250.00")
    assert account.credit_balance == Money.zero()
    credit_row = next(
        row
        for row in app.purchasing.list_supplier_payments(supplier_a, actor=owner)
        if row.id == credit_payment
    )
    assert credit_row.allocated_total == Money.zero()
    assert credit_row.unallocated_total == Money("50.00")

    # (13) Reversal is documented, ADMIN-only and restores every balance.
    with pytest.raises(PermissionDeniedError):
        app.purchasing.reverse_payment(pharmacist, payment_split, reason="محاولة صيدلي")
    with pytest.raises(PermissionDeniedError):
        app.purchasing.reverse_payment(storekeeper, payment_split, reason="محاولة مخزن")
    app.purchasing.reverse_payment(owner, payment_split, reason="خطأ في التوزيع")
    a1 = _invoice(app, owner, invoice_a1)
    a2 = _invoice(app, owner, invoice_a2)
    assert a1.paid_total == Money("60.00") and a1.due_total == Money("200.00")
    assert a2.paid_total == Money("100.00") and a2.due_total == Money("200.00")
    assert _balance(app, owner, supplier_a) == Money("350.00")
    reversed_row = next(
        row
        for row in app.purchasing.list_supplier_payments(supplier_a, actor=owner)
        if row.id == payment_split
    )
    assert reversed_row.status == "reversed"

    # (14) A linked supplier return lowers the due amount and the stock.  The
    # invoice-level discount is carried into the returned unit cost.
    a1 = _invoice(app, owner, invoice_a1)
    purchase_line_id = a1.lines[0].id
    app.purchasing.create_return(
        storekeeper,
        invoice_id=invoice_a1,
        lines=[(purchase_line_id, Quantity("50"))],
        reason="عبوات تالفة من التوريد",
    )
    a1 = _invoice(app, owner, invoice_a1)
    assert a1.returned_total == Money("65.00")
    assert a1.return_status == "partial"
    assert a1.due_total == Money("135.00")
    assert _on_hand(app, owner, paracetamol) == Quantity("150")
    assert _balance(app, owner, supplier_a) == Money("285.00")

    # (15) The cumulative return limit cannot be exceeded.
    with pytest.raises(ValidationError, match=r"يتجاوز|المتبقي القابل"):
        app.purchasing.create_return(
            storekeeper,
            invoice_id=invoice_a1,
            lines=[(purchase_line_id, Quantity("200"))],
            reason="محاولة إرجاع أكبر من المستلم",
        )
    assert _invoice(app, owner, invoice_a1).returned_total == Money("65.00")

    # (16) Statement: closing balance, type filter, opening balance, export.
    statement = app.purchasing.statement(owner, supplier_a)
    assert statement.closing_balance == Money("285.00")
    assert any(row.entry_type == "payment_reversal" for row in statement.rows)
    purchases_only = app.purchasing.statement(owner, supplier_a, entry_type="purchase")
    assert [row.entry_type for row in purchases_only.rows] == ["purchase"] * 3
    future = app.purchasing.statement(owner, supplier_a, date_from=_day(app, 1))
    assert future.rows == ()
    assert future.opening_balance == Money("285.00")
    assert future.closing_balance == Money("285.00")
    exported = app.purchasing.statement_for_export(pharmacist, supplier_a)
    assert exported.closing_balance == statement.closing_balance
    with pytest.raises(PermissionDeniedError):
        app.purchasing.statement_for_export(storekeeper, supplier_a)

    # (17) Aging buckets use the due date, falling back to the invoice date.
    for offset_invoice, offset_due, total in (
        (-5, 10, "100.00"),
        (-20, -10, "200.00"),
        (-50, -40, "300.00"),
        (-75, -65, "500.00"),
        (-100, -95, "400.00"),
    ):
        invoice_id = _purchase(
            app,
            owner,
            supplier_b,
            product_id=ointment,
            unit_name="أنبوب",
            qty="10",
            cost=str(Money(total).amount / 10),
            batch_no=f"DELTA-{abs(offset_invoice)}",
            invoice_date=_day(app, offset_invoice),
            due_date=_day(app, offset_due),
        )
        assert _invoice(app, owner, invoice_id).total == Money(total)
    aging = {row.supplier_id: row for row in app.purchasing.supplier_aging(owner)}
    assert supplier_b in aging
    aging_b = aging[supplier_b]
    # The five invoices carry explicit due dates; the earlier one (step 11) has
    # none, so the report reports a mixed basis and falls back to invoice_date.
    assert aging_b.basis == "mixed"
    assert aging_b.not_due == Money("300.00")
    assert aging_b.days_1_30 == Money("200.00")
    assert aging_b.days_31_60 == Money("300.00")
    assert aging_b.days_61_90 == Money("500.00")
    assert aging_b.over_90 == Money("400.00")
    assert aging_b.invoice_count == 6
    assert _balance(app, owner, supplier_b) == Money("1700.00")

    # (18) Cash POS sale through barcode scanning (EAN-13, Code 128, internal).
    cash_sale = _cash_sale(app, cashier, [ean13, "AMOX-SYR-60", "900001"], tendered="100")
    cash_detail = app.sales.get_sale(cash_sale, actor=cashier)
    assert cash_detail.total == Money("59.00")
    assert cash_detail.paid_total == Money("59.00")
    assert _on_hand(app, owner, paracetamol) == Quantity("149")
    assert _on_hand(app, owner, syrup) == Quantity("9")
    assert _on_hand(app, owner, ointment) == Quantity("59")

    # (19) Credit sale with a down payment, then a partial collection.
    customer_id = add_customer(app, pharmacist, name="عميل التشغيل", credit_limit="2000")
    cart = app.pos.new_cart()
    app.pos.scan(cashier, cart, make_ean13("622356789012"), Quantity("10"))
    credit_sale = app.sales.post_sale(
        cashier,
        cart,
        payment_type="credit",
        customer_id=customer_id,
        down_payment=Money("10.00"),
    )
    assert credit_sale.total == Money("35.00")
    assert credit_sale.paid_total == Money("10.00")
    assert credit_sale.due_total == Money("25.00")
    app.customers.collect_payment(
        cashier,
        customer_id=customer_id,
        amount=Money("15.00"),
        notes="تحصيل جزئي",
    )
    customer = next(
        row
        for row in app.customers.list_customers(text="عميل التشغيل", actor=owner)
        if row.id == customer_id
    )
    assert customer.balance == Money("10.00")

    # (20) An inspected sales return is restocked and refunded from the drawer.
    lines = app.sales.get_sale(cash_sale, actor=cashier).lines
    syrup_line = next(line for line in lines if line.product_id == syrup)
    app.sales.return_sale(
        pharmacist,
        sale_id=cash_sale,
        lines=[
            ReturnLineInput(
                sale_item_id=syrup_line.id,
                qty_units=Quantity("1"),
                disposition="restock",
                inspection_reference="INSP-6A-1",
            )
        ],
        refund_mode="cash",
        reason="عبوة تالفة أُعيدت للصيدلية",
    )
    assert _on_hand(app, owner, syrup) == Quantity("10")

    # (21) The storekeeper adjusts a damaged batch and writes off another one.
    paracetamol_batch = app.inventory.list_batches(actor=storekeeper, product_id=paracetamol)[0]
    app.inventory.adjust(
        storekeeper,
        batch_id=paracetamol_batch.id,
        qty_delta=Quantity("-2"),
        reason="تلف أثناء التخزين",
    )
    ointment_batch = next(
        batch
        for batch in app.inventory.list_batches(actor=storekeeper, product_id=ointment)
        if batch.qty_on_hand == Quantity("10")
    )
    app.inventory.write_off(
        storekeeper,
        batch_id=ointment_batch.id,
        reason="عبوة مفتوحة",
        approver="أمين المخزن",
    )

    # (22) Final stock: every movement of the day is accounted for.
    assert _on_hand(app, owner, paracetamol) == Quantity("147")
    assert _on_hand(app, owner, syrup) == Quantity("10")
    assert _on_hand(app, owner, vitamin_d) == Quantity("90")
    assert _on_hand(app, owner, ointment) == Quantity("49")
    assert _on_hand(app, owner, eye_drops) == Quantity("0")

    # (23) Ledger integrity: suppliers, customer and cash expectations.
    for supplier_id in (supplier_a, supplier_b):
        ok, message = app.purchasing.supplier_balance_equals_ledger(supplier_id, actor=owner)
        assert ok, message
    ok, message = app.customers.balance_equals_ledger(customer_id, actor=owner)
    assert ok, message
    summary = app.cash.shift_summary(shift_id, actor=owner)
    assert summary.sales_total == Money("94.00")
    assert summary.expenses_total == Money("0.00")
    assert summary.cash_in == Money("84.00")
    assert summary.cash_out == Money("345.00")
    assert summary.expected_cash == Money("739.00")

    # (24) Shift close balances exactly, and the audit trail is intact.
    expected = app.sales.expected_cash_for_shift(shift_id, actor=owner)
    closed = app.cash.close_shift(cashier, counted_cash=expected, reason="إغلاق يوم التشغيل")
    assert closed.status == "closed"
    assert closed.variance == Money.zero()
    actions = {row.action for row in app.audit.entries(actor=owner, limit=1000)}
    assert {
        "purchase.post",
        "supplier.payment",
        "supplier.payment.reverse",
        "purchase.return",
        "sale.post",
        "shift.close",
    } <= actions
    valid, message = app.audit.verify(owner)
    assert valid, message
    assert app.purchasing.supplier_aging(owner, as_of=today)


def test_wedge_scanner_reaches_pos_for_every_symbology(
    qtbot: object, container: object, admin: object
) -> None:
    """A simulated hardware wedge must route to POS and add the scanned lines."""
    from pharmadesk.ui.main_window import MainWindow
    from pharmadesk.ui.pages.pos import PosPage

    app = _app(container)
    owner = _actor(admin)
    supplier_id = add_supplier(app, owner)
    gtin13 = make_ean13("622356789012")
    scans = [
        (make_ean13("622100000001"), make_ean13("622100000001")),
        (_ean8("6223000"), _ean8("6223000")),
        (_upc_a("62220000001"), _upc_a("62220000001")),
        ("AMOX-SYR-60", "AMOX-SYR-60"),
        (f"010{gtin13}1728123110LOT-D3{GS}21SER-D3", gtin13),
    ]
    for index, (_code, registered) in enumerate(scans):
        product_id = _product(
            app,
            owner,
            name=f"صنف مسح {index}",
            base_unit="علبة",
            price="10.00",
            barcode=registered,
        )
        stock_in(app, owner, product_id, qty="5", cost="4.00", supplier_id=supplier_id)
    open_shift(app, owner, opening_float="500")

    window: MainWindow = MainWindow(app)
    assert hasattr(qtbot, "addWidget")
    qtbot.addWidget(window)  # type: ignore[attr-defined]
    window.show()
    try:
        for code, _registered in scans:
            window.simulate_scan(code)
            qtbot.wait(20)  # type: ignore[attr-defined]
            assert window.active_key() == "pos"
        page = window.current_page()
        assert isinstance(page, PosPage)
        assert page.table.rowCount() == len(scans)
        assert page.cart.totals().total == Money("50.00")
        # The cart is still postable after a wedge burst.
        result = app.sales.post_sale(owner, page.cart, payment_type="cash", tendered=Money("100"))
        assert result.total == Money("50.00")
    finally:
        window.close()


# Imported late to keep the module import order stable for ruff.
from pharmadesk.application.dto import ReturnLineInput  # noqa: E402

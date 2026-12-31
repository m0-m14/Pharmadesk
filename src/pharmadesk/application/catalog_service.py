"""Product catalogue, packaging units, barcodes and price history."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from pharmadesk.application.audit import write_audit
from pharmadesk.application.dto import (
    AlternativeRow,
    BarcodeCheck,
    BarcodeMatch,
    BarcodeRow,
    IngredientInput,
    IngredientRow,
    PriceHistoryRow,
    ProductDetail,
    ProductInput,
    ProductRow,
    ProductSuggestion,
    UnitInput,
    UnitRow,
)
from pharmadesk.application.errors import ConflictError, NotFoundError, ValidationError
from pharmadesk.application.fuzzy_search import (
    FUZZY_FEW_RESULTS,
    FUZZY_MAX_RESULTS,
    FUZZY_THRESHOLD,
    FuzzyMatcher,
    fuzzy_query_tokens,
)
from pharmadesk.application.ids import new_uid
from pharmadesk.application.permissions import (
    CATALOGUE_EDIT,
    CATALOGUE_PRICE_CHANGE,
    CATALOGUE_READ,
    PURCHASES_POST,
    REPORTS_COST,
    REPORTS_VIEW,
    SALES_CREATE,
    Actor,
    require,
    require_any,
)
from pharmadesk.application.search import contains as folded_contains
from pharmadesk.application.stock_queries import (
    sellable_by_product,
    sellable_by_products,
    sellable_condition,
    sellable_total,
)
from pharmadesk.application.unit_inference import canonical_sub_unit_name
from pharmadesk.application.unit_pricing import derive_sub_unit, plan_derived_repricing
from pharmadesk.domain.barcode import (
    BarcodeError,
    BarcodeSymbology,
    ean13_check_digit,
    parse_barcode,
    validate_barcode,
)
from pharmadesk.domain.clock import Clock, SystemClock
from pharmadesk.domain.drug import (
    DrugDataError,
    DrugSignature,
    IngredientSpec,
    Strength,
    build_signature,
    form_label,
    normalize_form,
    normalize_ingredient,
    parse_strength,
    signatures_match,
)
from pharmadesk.domain.money import Money
from pharmadesk.domain.pricing import normalize_tax_category
from pharmadesk.domain.quantity import Quantity
from pharmadesk.domain.text import compact_text, normalize_digits, search_tokens
from pharmadesk.infrastructure.persistence.models import (
    Barcode,
    Batch,
    Category,
    Manufacturer,
    Product,
    ProductIngredient,
    ProductPriceHistory,
    ProductUnit,
    PurchaseInvoice,
    PurchaseItem,
    Sale,
    SaleItem,
    Supplier,
    User,
)
from pharmadesk.infrastructure.persistence.session import Database, get_setting, utc_now_iso


def _suggestion_rank(product: Product, folded_query: str, barcode_product_ids: set[int]) -> int:
    """Rank live-search matches: barcode, code, exact name, prefix, then contains.

    The rank uses text positions only.  It never claims that two products are
    interchangeable or therapeutically equivalent.
    """
    if product.id in barcode_product_ids:
        return 0
    if product.search_code == folded_query:
        return 1
    if product.search_name_ar == folded_query:
        return 2
    if product.search_scientific == folded_query or product.search_name_en == folded_query:
        return 3
    if product.search_name_ar.startswith(folded_query):
        return 4
    if product.search_scientific.startswith(folded_query) or product.search_name_en.startswith(
        folded_query
    ):
        return 5
    return 6


_STRENGTH_SCALE = 1000


def _to_scaled(value: Decimal) -> int:
    """Store a three-decimal drug strength as an exact integer."""
    scaled = value.scaleb(3)
    if scaled != scaled.to_integral_value():
        raise DrugDataError("التركيز يسمح بثلاث منازل عشرية على الأكثر")
    return int(scaled)


def _from_scaled(value: int) -> Decimal:
    return Decimal(value).scaleb(-3)


def _strength_from_row(row: ProductIngredient) -> Strength:
    per_quantity = None if row.per_quantity is None else _from_scaled(row.per_quantity)
    return Strength(
        value=_from_scaled(row.strength_value),
        unit=row.strength_unit,
        per_quantity=per_quantity,
        per_unit=row.per_unit,
    )


def _strength_storage_key(strength: Strength) -> tuple[int, str, int | None, str | None]:
    return (
        _to_scaled(strength.value),
        strength.unit,
        None if strength.per_quantity is None else _to_scaled(strength.per_quantity),
        strength.per_unit,
    )


def _money_label(value: Money) -> str:
    return f"{value.amount:,.2f}"


def _qty_label(value: Quantity) -> str:
    text = f"{value.amount:.3f}".rstrip("0").rstrip(".")
    return text or "0"


def _ingredient_summary(rows: Sequence[ProductIngredient]) -> str:
    return " + ".join(f"{row.name} {_strength_from_row(row).text()}" for row in rows)


def _ingredient_row(row: ProductIngredient) -> IngredientRow:
    strength = _strength_from_row(row)
    return IngredientRow(
        id=row.id,
        name=row.name,
        strength_text=strength.text(),
        strength_value=f"{strength.value.normalize():f}",
        strength_unit=strength.unit,
        per_quantity=(
            None if strength.per_quantity is None else f"{strength.per_quantity.normalize():f}"
        ),
        per_unit=strength.per_unit,
        catalog_source=row.catalog_source,
    )


class CatalogService:
    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self._db = db
        self._clock = clock or SystemClock()

    # ------------------------------------------------------------------ reads
    def search_products(
        self,
        *,
        actor: Actor,
        text: str = "",
        include_inactive: bool = False,
        limit: int = 200,
        stock_filter: str = "all",
        ingredient: str = "",
        form: str = "",
        strength: str = "",
        catalog_source: str = "",
        trade_status: str = "",
    ) -> list[ProductRow]:
        require(actor, CATALOGUE_READ)
        if stock_filter not in {"all", "low", "out", "dormant"}:
            raise ValidationError("مرشح المخزون غير صالح")
        if catalog_source not in {"", "all", "local", "catalog"}:
            raise ValidationError("مرشح مصدر الكتالوج غير صالح")
        if trade_status not in {"", "all", "active", "suspended", "withdrawn"}:
            raise ValidationError("مرشح حالة التداول غير صالح")
        with self._db.read() as session:
            base_query = select(Product)
            if not include_inactive:
                base_query = base_query.where(Product.is_active.is_(True))
            cleaned = normalize_digits(text).strip()
            tokens = search_tokens(cleaned)
            normalized_ingredient = normalize_ingredient(ingredient) if ingredient.strip() else ""
            if ingredient.strip() and not normalized_ingredient:
                raise ValidationError("اسم المادة الفعالة غير صالح")
            if normalized_ingredient:
                ingredient_products = select(ProductIngredient.product_id).where(
                    ProductIngredient.normalized_name.like(f"%{normalized_ingredient}%")
                )
                base_query = base_query.where(Product.id.in_(ingredient_products))
            if form.strip():
                base_query = base_query.where(Product.form.ilike(f"%{compact_text(form)}%"))
            if catalog_source and catalog_source != "all":
                base_query = base_query.where(Product.catalog_source == catalog_source)
            if trade_status and trade_status != "all":
                base_query = base_query.where(Product.trade_status == trade_status)
            if strength.strip():
                strength_text = compact_text(strength)
                conditions = [Product.strength.ilike(f"%{normalize_digits(strength_text)}%")]
                try:
                    parsed_strength = parse_strength(strength_text)
                except DrugDataError:
                    parsed_strength = None
                if parsed_strength is not None:
                    conditions.append(
                        Product.id.in_(
                            select(ProductIngredient.product_id).where(
                                ProductIngredient.strength_value
                                == _to_scaled(parsed_strength.value),
                                ProductIngredient.strength_unit == parsed_strength.unit,
                            )
                        )
                    )
                base_query = base_query.where(or_(*conditions))
            if stock_filter != "all":
                today_iso = self._clock.today().isoformat()
                sellable_subquery = (
                    select(
                        Batch.product_id.label("product_id"),
                        func.coalesce(func.sum(Batch.qty_on_hand_base), 0).label("qty"),
                    )
                    .where(sellable_condition(today_iso))
                    .group_by(Batch.product_id)
                    .subquery()
                )
                sellable_qty = func.coalesce(sellable_subquery.c.qty, 0)
                base_query = base_query.outerjoin(
                    sellable_subquery, sellable_subquery.c.product_id == Product.id
                )
                if stock_filter == "low":
                    base_query = base_query.where(
                        Product.min_stock_base > Quantity.zero(),
                        sellable_qty <= Product.min_stock_base,
                    )
                elif stock_filter == "out":
                    base_query = base_query.where(sellable_qty <= Quantity.zero())
                else:
                    dormant_days = max(
                        1, int(str(get_setting(session, "dashboard.dormant_days", 60)))
                    )
                    start = (self._clock.today() - timedelta(days=dormant_days)).isoformat()
                    recent_sales = (
                        select(SaleItem.product_id.label("product_id"))
                        .join(Sale, Sale.id == SaleItem.sale_id)
                        .where(
                            Sale.status == "posted",
                            Sale.business_date >= start,
                        )
                        .group_by(SaleItem.product_id)
                        .subquery()
                    )
                    base_query = base_query.outerjoin(
                        recent_sales, recent_sales.c.product_id == Product.id
                    ).where(
                        sellable_qty > Quantity.zero(),
                        recent_sales.c.product_id.is_(None),
                    )
            query = base_query
            if tokens:
                barcode_products = select(Barcode.product_id).where(Barcode.barcode == cleaned)
                token_conditions = []
                for token in tokens:
                    token_ingredient = normalize_ingredient(token)
                    options = [
                        folded_contains(Product.search_name_ar, token),
                        folded_contains(Product.search_name_en, token),
                        folded_contains(Product.search_scientific, token),
                        folded_contains(Product.search_code, token),
                    ]
                    if len(token_ingredient) >= 3:
                        options.append(
                            Product.id.in_(
                                select(ProductIngredient.product_id).where(
                                    ProductIngredient.normalized_name.like(f"%{token_ingredient}%")
                                )
                            )
                        )
                    token_conditions.append(or_(*options))
                query = query.where(or_(Product.id.in_(barcode_products), and_(*token_conditions)))
            products = list(
                session.scalars(query.order_by(Product.name_ar).limit(limit)).all()
            )
            if tokens and len(products) < min(limit, FUZZY_FEW_RESULTS):
                fuzzy_tokens = fuzzy_query_tokens(tokens)
                if fuzzy_tokens:
                    existing_ids = {product.id for product in products}
                    fuzzy_rows = session.execute(
                        base_query.with_only_columns(
                            Product.id,
                            Product.search_name_ar,
                            Product.search_name_en,
                            Product.search_scientific,
                            Product.search_code,
                        )
                    ).all()
                    matcher = FuzzyMatcher(fuzzy_tokens)
                    scored: list[tuple[float, int]] = []
                    for row in fuzzy_rows:
                        product_id, name_ar, name_en, scientific, code = row
                        if product_id in existing_ids:
                            continue
                        score = matcher.score_folded((name_ar, name_en, scientific, code))
                        if score >= FUZZY_THRESHOLD:
                            scored.append((score, int(product_id)))
                    scored.sort(key=lambda item: (-item[0], item[1]))
                    remaining = max(0, limit - len(products))
                    selected_ids = [
                        product_id
                        for _score, product_id in scored[: min(remaining, FUZZY_MAX_RESULTS)]
                    ]
                    if selected_ids:
                        score_by_id = {
                            product_id: score for score, product_id in scored
                        }
                        fuzzy_products = list(
                            session.scalars(
                                base_query.where(Product.id.in_(selected_ids))
                            ).all()
                        )
                        fuzzy_products.sort(key=lambda p: (-score_by_id[p.id], p.id))
                        products.extend(fuzzy_products)
            category_names = {
                category.id: category.name_ar
                for category in session.scalars(select(Category)).all()
            }
            manufacturer_names = {
                manufacturer.id: manufacturer.name
                for manufacturer in session.scalars(select(Manufacturer)).all()
            }
            barcode_by_product = self._primary_barcode_map(session, [p.id for p in products])
            sellable_map = sellable_by_product(session, self._clock.today().isoformat())
            summaries = self._ingredient_summary_map(session, [p.id for p in products])
            return [
                ProductRow(
                    id=product.id,
                    name_ar=product.name_ar,
                    scientific_name=product.scientific_name,
                    form=product.form,
                    strength=product.strength,
                    internal_code=product.internal_code or "",
                    barcode=barcode_by_product.get(product.id, ""),
                    retail_price=product.retail_price,
                    on_hand=product.on_hand_base,
                    min_stock=product.min_stock_base,
                    category=category_names.get(product.category_id or -1, ""),
                    manufacturer=manufacturer_names.get(product.manufacturer_id or -1, ""),
                    is_active=product.is_active,
                    is_prescription=product.is_prescription,
                    sellable=sellable_map.get(product.id, Quantity.zero()),
                    route=product.route,
                    pack_size=product.pack_size,
                    atc_code=product.atc_code,
                    registration_no=product.registration_no,
                    storage_conditions=product.storage_conditions,
                    ingredients_summary=summaries.get(product.id, ""),
                    trade_status=product.trade_status,
                    catalog_source=product.catalog_source,
                    catalog_global_code=product.catalog_global_code or "",
                    catalog_sequence=product.catalog_sequence,
                    tax_category=normalize_tax_category(product.tax_category),
                )
                for product in products
            ]

    def quick_search(self, *, actor: Actor, text: str, limit: int = 8) -> list[ProductSuggestion]:
        """Live POS search: small, ranked and free of cost data.

        Exact barcode/code/name matches are placed first so pressing Enter after
        typing a name or scanning a short code adds the expected product.  Only
        the handful of rows that will be displayed get a sellable-stock query,
        which keeps keystroke latency independent of catalogue size.
        """
        require(actor, CATALOGUE_READ)
        cleaned = normalize_digits(text).strip()
        if not cleaned:
            return []
        limit = max(1, min(limit, 20))
        tokens = search_tokens(cleaned)
        folded_query = " ".join(tokens)
        if not folded_query:
            return []
        with self._db.read() as session:
            barcode_ids = set(
                session.scalars(select(Barcode.product_id).where(Barcode.barcode == cleaned)).all()
            )
            # Ingredient matches are resolved once per search token instead of a
            # correlated subquery that would run for every catalogue row.
            ingredient_ids: set[int] = set()
            token_ingredient_ids: dict[str, list[int]] = {}
            for token in tokens:
                key = normalize_ingredient(token)
                if len(key) < 3:
                    token_ingredient_ids[token] = []
                    continue
                ids = list(
                    session.scalars(
                        select(ProductIngredient.product_id)
                        .where(ProductIngredient.normalized_name.like(f"%{key}%"))
                        .distinct()
                    ).all()
                )
                token_ingredient_ids[token] = [int(value) for value in ids]
                ingredient_ids.update(token_ingredient_ids[token])

            # Pull exact code/name matches separately so a large "contains"
            # result set can never push the exact product out of the candidates.
            exact_matches = session.scalars(
                select(Product).where(
                    Product.is_active.is_(True),
                    Product.trade_status == "active",
                    or_(
                        Product.search_code == folded_query,
                        Product.search_name_ar == folded_query,
                        Product.search_name_en == folded_query,
                        Product.search_scientific == folded_query,
                        Product.id.in_(barcode_ids),
                        Product.id.in_(ingredient_ids),
                    ),
                )
            ).all()
            candidates: dict[int, Product] = {product.id: product for product in exact_matches}
            token_conditions = []
            for token in tokens:
                options = [
                    folded_contains(Product.search_name_ar, token),
                    folded_contains(Product.search_name_en, token),
                    folded_contains(Product.search_scientific, token),
                    folded_contains(Product.search_code, token),
                ]
                ingredient_ids_for_token = token_ingredient_ids.get(token, [])
                if ingredient_ids_for_token:
                    options.append(Product.id.in_(ingredient_ids_for_token))
                token_conditions.append(or_(*options))
            broad_query = select(Product).where(
                Product.is_active.is_(True),
                Product.trade_status == "active",
                or_(
                    Product.id.in_(barcode_ids),
                    and_(*token_conditions),
                ),
            )
            for product in session.scalars(broad_query.limit(limit * 6)).all():
                candidates.setdefault(product.id, product)
            products = list(candidates.values())
            products.sort(
                key=lambda product: (
                    _suggestion_rank(product, folded_query, barcode_ids),
                    product.name_ar,
                )
            )
            if len(products) < min(limit, FUZZY_FEW_RESULTS):
                fuzzy_tokens = fuzzy_query_tokens(tokens)
                if fuzzy_tokens:
                    existing_ids = {product.id for product in products}
                    fuzzy_rows = session.execute(
                        select(
                            Product.id,
                            Product.search_name_ar,
                            Product.search_name_en,
                            Product.search_scientific,
                            Product.search_code,
                        ).where(
                            Product.is_active.is_(True),
                            Product.trade_status == "active",
                        )
                    ).all()
                    matcher = FuzzyMatcher(fuzzy_tokens)
                    scored: list[tuple[float, int]] = []
                    for row in fuzzy_rows:
                        product_id, name_ar, name_en, scientific, code = row
                        if product_id in existing_ids:
                            continue
                        score = matcher.score_folded((name_ar, name_en, scientific, code))
                        if score >= FUZZY_THRESHOLD:
                            scored.append((score, int(product_id)))
                    scored.sort(key=lambda item: (-item[0], item[1]))
                    remaining = max(0, min(limit, FUZZY_MAX_RESULTS) - len(products))
                    selected_ids = [
                        product_id for _score, product_id in scored[:remaining]
                    ]
                    if selected_ids:
                        score_by_id = {
                            product_id: score for score, product_id in scored
                        }
                        fuzzy_products = list(
                            session.scalars(
                                select(Product).where(Product.id.in_(selected_ids))
                            ).all()
                        )
                        fuzzy_products.sort(
                            key=lambda product: (-score_by_id[product.id], product.id)
                        )
                        products.extend(fuzzy_products)
            products = products[:limit]
            product_ids = [product.id for product in products]
            units = session.scalars(
                select(ProductUnit)
                .where(ProductUnit.product_id.in_(product_ids))
                .order_by(ProductUnit.is_default_sale.desc(), ProductUnit.id)
            ).all()
            default_units: dict[int, ProductUnit] = {}
            for unit in units:
                default_units.setdefault(unit.product_id, unit)
            barcodes = self._primary_barcode_map(session, product_ids)
            sellable = sellable_by_products(session, product_ids, self._clock.today().isoformat())
            summaries = self._ingredient_summary_map(session, product_ids)
            return [
                ProductSuggestion(
                    product_id=product.id,
                    name_ar=product.name_ar,
                    scientific_name=product.scientific_name,
                    form=product.form,
                    strength=product.strength,
                    unit_name=(
                        default_units[product.id].name_ar
                        if product.id in default_units
                        else product.base_unit_name
                    ),
                    retail_price=(
                        default_units[product.id].retail_price
                        if product.id in default_units
                        else product.retail_price
                    ),
                    sellable=sellable.get(product.id, Quantity.zero()),
                    barcode=barcodes.get(product.id, ""),
                    is_prescription=product.is_prescription,
                    ingredients_summary=summaries.get(product.id, ""),
                )
                for product in products
            ]

    def _primary_barcode_map(self, session: Session, product_ids: list[int]) -> dict[int, str]:
        if not product_ids:
            return {}
        rows = session.execute(
            select(Barcode.product_id, Barcode.barcode, Barcode.is_primary)
            .where(Barcode.product_id.in_(product_ids))
            .order_by(Barcode.is_primary.desc(), Barcode.id)
        ).all()
        result: dict[int, str] = {}
        for product_id, barcode, _primary in rows:
            result.setdefault(product_id, barcode)
        return result

    def get_product(self, product_id: int, *, actor: Actor) -> ProductDetail:
        """Return product details; purchase cost is denied unless authorised.

        The actor is mandatory so a new UI screen cannot read the catalogue
        without an authenticated principal, and cost always follows
        ``REPORTS_COST`` (or the purchase role) rather than being assumed.
        """
        require(actor, CATALOGUE_READ)
        show_cost = actor.can(REPORTS_COST) or actor.can(PURCHASES_POST)
        with self._db.read() as session:
            product = session.get(Product, product_id)
            if product is None:
                raise NotFoundError("الصنف غير موجود")
            category = session.get(Category, product.category_id) if product.category_id else None
            manufacturer = (
                session.get(Manufacturer, product.manufacturer_id)
                if product.manufacturer_id
                else None
            )
            units = session.scalars(
                select(ProductUnit)
                .where(ProductUnit.product_id == product_id)
                .order_by(ProductUnit.factor_to_base, ProductUnit.id)
            ).all()
            barcodes = session.scalars(
                select(Barcode).where(Barcode.product_id == product_id).order_by(Barcode.id)
            ).all()
            ingredients = session.scalars(
                select(ProductIngredient)
                .where(ProductIngredient.product_id == product_id)
                .order_by(ProductIngredient.sort_order, ProductIngredient.id)
            ).all()
            unit_names = {unit.id: unit.name_ar for unit in units}
            barcodes_by_unit: dict[int, list[str]] = {}
            for barcode in barcodes:
                barcodes_by_unit.setdefault(barcode.unit_id, []).append(barcode.barcode)
            return ProductDetail(
                id=product.id,
                name_ar=product.name_ar,
                name_en=product.name_en,
                scientific_name=product.scientific_name,
                form=product.form,
                strength=product.strength,
                internal_code=product.internal_code or "",
                category_id=product.category_id,
                manufacturer_id=product.manufacturer_id,
                category=category.name_ar if category else "",
                manufacturer=manufacturer.name if manufacturer else "",
                base_unit_name=product.base_unit_name,
                is_prescription=product.is_prescription,
                min_stock=product.min_stock_base,
                retail_price=product.retail_price,
                cost_wac=product.cost_wac if show_cost else Money.zero(),
                on_hand=product.on_hand_base,
                is_active=product.is_active,
                units=tuple(
                    UnitRow(
                        id=unit.id,
                        name_ar=unit.name_ar,
                        factor_to_base=unit.factor_to_base,
                        retail_price=unit.retail_price,
                        is_default_sale=unit.is_default_sale,
                        is_default_purchase=unit.is_default_purchase,
                        barcodes=tuple(barcodes_by_unit.get(unit.id, [])),
                        catalog_source=unit.catalog_source,
                    )
                    for unit in units
                ),
                barcodes=tuple(
                    BarcodeRow(
                        id=barcode.id,
                        barcode=barcode.barcode,
                        unit_id=barcode.unit_id,
                        unit_name=unit_names.get(barcode.unit_id, ""),
                        symbology=barcode.symbology,
                        is_primary=barcode.is_primary,
                        catalog_source=barcode.catalog_source,
                    )
                    for barcode in barcodes
                ),
                route=product.route,
                pack_size=product.pack_size,
                atc_code=product.atc_code,
                registration_no=product.registration_no,
                storage_conditions=product.storage_conditions,
                ingredients=tuple(_ingredient_row(ingredient) for ingredient in ingredients),
                trade_status=product.trade_status,
                catalog_source=product.catalog_source,
                catalog_global_code=product.catalog_global_code or "",
                catalog_sequence=product.catalog_sequence,
                tax_category=normalize_tax_category(product.tax_category),
            )

    def list_ingredients(self, actor: Actor, product_id: int) -> list[IngredientRow]:
        require(actor, CATALOGUE_READ)
        with self._db.read() as session:
            if session.get(Product, product_id) is None:
                raise NotFoundError("الصنف غير موجود")
            rows = session.scalars(
                select(ProductIngredient)
                .where(ProductIngredient.product_id == product_id)
                .order_by(ProductIngredient.sort_order, ProductIngredient.id)
            ).all()
            return [_ingredient_row(row) for row in rows]

    def alternatives(
        self, actor: Actor, product_id: int, *, limit: int = 50
    ) -> list[AlternativeRow]:
        """Catalogue-only exact matches. Never a clinical recommendation.

        A candidate qualifies only when the complete active-ingredient set, every
        strength and the solid dosage form match exactly.  Brand names, ATC codes
        and text similarity are deliberately ignored.  Products with incomplete
        data, liquids or topical forms return no automatic candidates.
        """
        require(actor, CATALOGUE_READ)
        limit = max(1, min(limit, 200))
        with self._db.read() as session:
            source = session.get(Product, product_id)
            if source is None:
                raise NotFoundError("الصنف غير موجود")
            source_rows = session.scalars(
                select(ProductIngredient).where(ProductIngredient.product_id == product_id)
            ).all()
            source_signature = self._signature(source, source_rows)
            if source_signature.key() is None:
                return []
            candidate_ids = list(
                session.scalars(
                    select(ProductIngredient.product_id)
                    .where(ProductIngredient.product_id != product_id)
                    .distinct()
                ).all()
            )
            if not candidate_ids:
                return []
            candidates = session.scalars(
                select(Product)
                .where(Product.is_active.is_(True), Product.id.in_(candidate_ids))
                .order_by(Product.name_ar)
            ).all()
            rows_by_product: dict[int, list[ProductIngredient]] = {}
            for row in session.scalars(
                select(ProductIngredient)
                .where(ProductIngredient.product_id.in_([item.id for item in candidates]))
                .order_by(ProductIngredient.sort_order, ProductIngredient.id)
            ).all():
                rows_by_product.setdefault(row.product_id, []).append(row)
            matched: list[Product] = []
            for candidate in candidates:
                signature = self._signature(candidate, rows_by_product.get(candidate.id, []))
                if signatures_match(source_signature, signature):
                    matched.append(candidate)
                    if len(matched) >= limit:
                        break
            if not matched:
                return []
            matched_ids = [item.id for item in matched]
            manufacturers = {
                manufacturer.id: manufacturer.name
                for manufacturer in session.scalars(select(Manufacturer)).all()
            }
            default_units: dict[int, ProductUnit] = {}
            for unit in session.scalars(
                select(ProductUnit)
                .where(ProductUnit.product_id.in_(matched_ids))
                .order_by(ProductUnit.is_default_sale.desc(), ProductUnit.id)
            ).all():
                default_units.setdefault(unit.product_id, unit)
            barcodes = self._primary_barcode_map(session, matched_ids)
            sellable = sellable_by_products(session, matched_ids, self._clock.today().isoformat())
            return [
                AlternativeRow(
                    product_id=item.id,
                    name_ar=item.name_ar,
                    name_en=item.name_en,
                    scientific_name=item.scientific_name,
                    form=form_label(normalize_form(item.form) or "") or item.form,
                    strength=item.strength,
                    pack_size=item.pack_size,
                    manufacturer=manufacturers.get(item.manufacturer_id or -1, ""),
                    unit_name=(
                        default_units[item.id].name_ar
                        if item.id in default_units
                        else item.base_unit_name
                    ),
                    retail_price=(
                        default_units[item.id].retail_price
                        if item.id in default_units
                        else item.retail_price
                    ),
                    sellable=sellable.get(item.id, Quantity.zero()),
                    barcode=barcodes.get(item.id, ""),
                    route=item.route,
                )
                for item in matched
            ]

    def price_history(
        self, actor: Actor, product_id: int, *, limit: int = 200
    ) -> list[PriceHistoryRow]:
        """Selling-price changes plus purchase cost per supplier.

        Purchase cost rows are omitted entirely for actors without
        ``reports.cost`` or a purchasing role; the selling history stays visible.
        """
        require(actor, CATALOGUE_READ)
        show_cost = actor.can(REPORTS_COST) or actor.can(PURCHASES_POST)
        limit = max(1, min(limit, 500))
        with self._db.read() as session:
            if session.get(Product, product_id) is None:
                raise NotFoundError("الصنف غير موجود")
            users = {user.id: user.full_name for user in session.scalars(select(User)).all()}
            units = {
                unit.id: unit.name_ar
                for unit in session.scalars(
                    select(ProductUnit).where(ProductUnit.product_id == product_id)
                ).all()
            }
            rows: list[PriceHistoryRow] = []
            for history in session.scalars(
                select(ProductPriceHistory)
                .where(ProductPriceHistory.product_id == product_id)
                .order_by(ProductPriceHistory.changed_at.desc())
                .limit(limit)
            ).all():
                rows.append(
                    PriceHistoryRow(
                        date=history.changed_at[:10],
                        kind="بيع",
                        reference=units.get(history.unit_id or -1, ""),
                        supplier="",
                        unit_name=units.get(history.unit_id or -1, ""),
                        old_value=_money_label(history.old_price),
                        new_value=_money_label(history.new_price),
                        user_name=users.get(history.changed_by or -1, ""),
                        source=history.source,
                        catalog_sequence=history.catalog_sequence,
                    )
                )
            if show_cost:
                for item, invoice, supplier in session.execute(
                    select(PurchaseItem, PurchaseInvoice, Supplier)
                    .join(PurchaseInvoice, PurchaseInvoice.id == PurchaseItem.invoice_id)
                    .join(Supplier, Supplier.id == PurchaseInvoice.supplier_id)
                    .where(
                        PurchaseItem.product_id == product_id,
                        PurchaseInvoice.status != "draft",
                    )
                    .order_by(PurchaseInvoice.invoice_date.desc(), PurchaseItem.id.desc())
                    .limit(limit)
                ).all():
                    rows.append(
                        PriceHistoryRow(
                            date=invoice.invoice_date,
                            kind="شراء",
                            reference=invoice.doc_no,
                            supplier=supplier.name,
                            unit_name=units.get(item.unit_id, ""),
                            old_value="",
                            new_value=_money_label(item.unit_cost_base),
                        )
                    )
            rows.sort(key=lambda row: row.date, reverse=True)
            return rows[:limit]

    def possible_duplicates(
        self,
        actor: Actor,
        *,
        name_ar: str,
        scientific_name: str = "",
        form: str = "",
        strength: str = "",
        exclude_id: int | None = None,
        limit: int = 10,
    ) -> list[ProductRow]:
        """Advisory duplicate hints; never blocks saving a legitimate package.

        Only barcodes and internal codes are hard conflicts.  This helper lets the
        UI warn about a likely repeated product while the pharmacist decides.
        """
        require(actor, CATALOGUE_READ)
        cleaned_name = compact_text(name_ar)
        cleaned_scientific = compact_text(scientific_name)
        cleaned_form = compact_text(form)
        cleaned_strength = compact_text(strength)
        if not any((cleaned_name, cleaned_scientific, cleaned_form and cleaned_strength)):
            return []
        conditions: list[ColumnElement[bool]] = []
        if cleaned_name:
            conditions.append(Product.name_ar.ilike(f"%{cleaned_name}%"))
        if cleaned_scientific:
            conditions.append(Product.scientific_name.ilike(f"%{cleaned_scientific}%"))
        if cleaned_form and cleaned_strength:
            conditions.append(
                Product.form.ilike(f"%{cleaned_form}%")
                & Product.strength.ilike(f"%{cleaned_strength}%")
            )
        query = select(Product).where(Product.is_active.is_(True), or_(*conditions))
        if exclude_id is not None:
            query = query.where(Product.id != exclude_id)
        with self._db.read() as session:
            found = session.scalars(query.limit(limit)).all()
            if not found:
                return []
            manufacturer_names = {
                manufacturer.id: manufacturer.name
                for manufacturer in session.scalars(select(Manufacturer)).all()
            }
            category_names = {
                category.id: category.name_ar
                for category in session.scalars(select(Category)).all()
            }
            summaries = self._ingredient_summary_map(session, [item.id for item in found])
            return [
                ProductRow(
                    id=item.id,
                    name_ar=item.name_ar,
                    scientific_name=item.scientific_name,
                    form=item.form,
                    strength=item.strength,
                    internal_code=item.internal_code or "",
                    barcode="",
                    retail_price=item.retail_price,
                    on_hand=item.on_hand_base,
                    min_stock=item.min_stock_base,
                    category=category_names.get(item.category_id or -1, ""),
                    manufacturer=manufacturer_names.get(item.manufacturer_id or -1, ""),
                    is_active=item.is_active,
                    is_prescription=item.is_prescription,
                    ingredients_summary=summaries.get(item.id, ""),
                    trade_status=item.trade_status,
                    catalog_source=item.catalog_source,
                    catalog_global_code=item.catalog_global_code or "",
                    catalog_sequence=item.catalog_sequence,
                    tax_category=normalize_tax_category(item.tax_category),
                )
                for item in found
            ]

    def find_by_barcode(self, value: str, *, actor: Actor) -> BarcodeMatch:
        """Resolve a scanned barcode; raises a clear Arabic error when unknown."""
        require(actor, CATALOGUE_READ)
        try:
            barcode = parse_barcode(value)
        except BarcodeError as exc:
            raise ValidationError(str(exc)) from exc
        with self._db.read() as session:
            match = None
            for key in barcode.lookup_keys:
                match = session.execute(
                    select(Barcode, ProductUnit, Product)
                    .join(ProductUnit, ProductUnit.id == Barcode.unit_id)
                    .join(Product, Product.id == Barcode.product_id)
                    .where(
                        Barcode.barcode == key,
                        Product.is_active.is_(True),
                        Product.trade_status == "active",
                    )
                ).first()
                if match is not None:
                    break
            if match is None:
                raise NotFoundError(
                    f"الباركود {barcode.value} غير مسجل في الأصناف. "
                    "يمكنك البحث بالاسم أو إضافة الصنف."
                )
            code, unit, product = match
            available = self._available_base(session, product.id)
            return BarcodeMatch(
                product_id=product.id,
                unit_id=unit.id,
                product_name=product.name_ar,
                unit_name=unit.name_ar,
                factor=unit.factor_to_base,
                unit_price=unit.retail_price,
                barcode=code.barcode,
                is_prescription=product.is_prescription,
                available_base=available,
                symbology=code.symbology,
                gtin=barcode.gtin,
                expiry_date=barcode.expiry_date.isoformat() if barcode.expiry_date else None,
                batch_no=barcode.batch_no,
                serial=barcode.serial,
            )

    def _available_base(self, session: Session, product_id: int) -> Quantity:
        """Sellable quantity only: active, positive and not past expiry."""
        return sellable_total(session, product_id, self._clock.today().isoformat())

    def sellable_base(self, product_id: int, *, actor: Actor) -> Quantity:
        """Public sellable balance used by the POS product picker."""
        require(actor, CATALOGUE_READ)
        with self._db.read() as session:
            return sellable_total(session, product_id, self._clock.today().isoformat())

    def test_barcode(self, value: str, *, actor: Actor) -> BarcodeCheck:
        require(actor, CATALOGUE_READ)
        try:
            barcode = parse_barcode(value)
        except BarcodeError as exc:
            return BarcodeCheck(valid=False, message=str(exc))
        with self._db.read() as session:
            row = session.execute(
                select(Barcode, Product, ProductUnit)
                .join(Product, Product.id == Barcode.product_id)
                .join(ProductUnit, ProductUnit.id == Barcode.unit_id)
                .where(Barcode.barcode.in_(barcode.lookup_keys))
            ).first()
        if row is None:
            return BarcodeCheck(
                valid=True,
                message=f"باركود صالح ({barcode.symbology}) وغير مسجل بعد.",
                normalized=barcode.value,
                symbology=barcode.symbology.value,
            )
        _code, product, unit = row
        return BarcodeCheck(
            valid=True,
            message=f"باركود صالح ومسجل للصنف: {product.name_ar} — {unit.name_ar}",
            normalized=barcode.value,
            symbology=barcode.symbology.value,
            product_name=product.name_ar,
            unit_name=unit.name_ar,
        )

    # ----------------------------------------------------------------- writes
    def create_product(self, actor: Actor, data: ProductInput) -> int:
        require(actor, CATALOGUE_EDIT)
        self._validate_product_input(data)
        with self._db.transaction() as session:
            if data.internal_code.strip():
                existing = session.scalar(
                    select(Product).where(Product.internal_code == data.internal_code.strip())
                )
                if existing is not None:
                    raise ConflictError("كود الصنف مستخدم بالفعل")
            product = Product(
                uid=new_uid(),
                internal_code=data.internal_code.strip() or None,
                name_ar=compact_text(data.name_ar),
                name_en=compact_text(data.name_en),
                scientific_name=compact_text(data.scientific_name),
                form=compact_text(data.form),
                strength=compact_text(data.strength),
                manufacturer_id=data.manufacturer_id,
                category_id=data.category_id,
                base_unit_name=compact_text(data.base_unit_name) or "قرص",
                is_prescription=data.is_prescription,
                route=compact_text(data.route),
                pack_size=compact_text(data.pack_size),
                atc_code=compact_text(data.atc_code).upper(),
                registration_no=compact_text(data.registration_no),
                storage_conditions=compact_text(data.storage_conditions),
                tax_category=normalize_tax_category(data.tax_category),
                min_stock_base=data.min_stock,
                is_active=True,
                cost_wac=Money.zero(),
                retail_price=data.retail_price,
                on_hand_base=Quantity.zero(),
                created_at=utc_now_iso(),
                updated_at=utc_now_iso(),
            )
            session.add(product)
            session.flush()
            units = data.units or (
                UnitInput(
                    name_ar=product.base_unit_name,
                    factor_to_base=Quantity("1"),
                    retail_price=data.retail_price,
                    is_default_sale=True,
                ),
            )
            default_set = False
            for unit_input in units:
                unit = ProductUnit(
                    product_id=product.id,
                    name_ar=compact_text(unit_input.name_ar),
                    factor_to_base=unit_input.factor_to_base,
                    retail_price=unit_input.retail_price,
                    is_default_sale=unit_input.is_default_sale or not default_set,
                    is_default_purchase=unit_input.is_default_purchase,
                )
                default_set = default_set or unit.is_default_sale
                session.add(unit)
                session.flush()
                if unit_input.barcode.strip():
                    self._insert_barcode(
                        session, product, unit, unit_input.barcode.strip(), is_primary=True
                    )
            default_unit = session.scalar(
                select(ProductUnit).where(
                    ProductUnit.product_id == product.id,
                    ProductUnit.is_default_sale.is_(True),
                )
            )
            if default_unit is not None:
                product.retail_price = default_unit.retail_price
            ingredient_rows = self._write_ingredients(session, product.id, data.ingredients)
            write_audit(
                session,
                actor=actor,
                action="product.create",
                entity_type="product",
                entity_uid=product.uid,
                after={
                    "name_ar": product.name_ar,
                    "retail_price": str(product.retail_price),
                    "tax_category": product.tax_category,
                    "ingredients": [_ingredient_summary(ingredient_rows)]
                    if ingredient_rows
                    else [],
                },
            )
            return product.id

    def update_product(
        self, actor: Actor, product_id: int, data: ProductInput, *, reason: str = ""
    ) -> int:
        require(actor, CATALOGUE_EDIT)
        self._validate_product_input(data)
        with self._db.transaction() as session:
            product = session.get(Product, product_id)
            if product is None:
                raise NotFoundError("الصنف غير موجود")
            before = {
                "name_ar": product.name_ar,
                "scientific_name": product.scientific_name,
                "retail_price": str(product.retail_price),
                "tax_category": normalize_tax_category(product.tax_category),
            }
            price_changed = data.retail_price != product.retail_price
            if price_changed and not actor.can(CATALOGUE_PRICE_CHANGE):
                raise ValidationError("لا تملك صلاحية تغيير سعر البيع")
            if data.internal_code.strip() and data.internal_code.strip() != product.internal_code:
                duplicate = session.scalar(
                    select(Product).where(
                        Product.internal_code == data.internal_code.strip(),
                        Product.id != product_id,
                    )
                )
                if duplicate is not None:
                    raise ConflictError("كود الصنف مستخدم بالفعل")
                product.internal_code = data.internal_code.strip() or None
            product.name_ar = compact_text(data.name_ar)
            product.name_en = compact_text(data.name_en)
            product.scientific_name = compact_text(data.scientific_name)
            product.form = compact_text(data.form)
            product.strength = compact_text(data.strength)
            product.route = compact_text(data.route)
            product.pack_size = compact_text(data.pack_size)
            product.atc_code = compact_text(data.atc_code).upper()
            product.registration_no = compact_text(data.registration_no)
            product.storage_conditions = compact_text(data.storage_conditions)
            product.manufacturer_id = data.manufacturer_id
            product.category_id = data.category_id
            product.tax_category = normalize_tax_category(data.tax_category)
            product.is_prescription = data.is_prescription
            product.min_stock_base = data.min_stock
            product.base_unit_name = compact_text(data.base_unit_name) or product.base_unit_name
            product.updated_at = utc_now_iso()

            existing_units = {
                unit.name_ar: unit
                for unit in session.scalars(
                    select(ProductUnit).where(ProductUnit.product_id == product_id)
                ).all()
            }
            price_changed_units: list[ProductUnit] = []
            for unit_input in data.units:
                name = compact_text(unit_input.name_ar)
                unit = existing_units.get(name)
                if unit is None:
                    unit = ProductUnit(
                        product_id=product.id,
                        name_ar=name,
                        factor_to_base=unit_input.factor_to_base,
                        retail_price=unit_input.retail_price,
                        is_default_sale=unit_input.is_default_sale,
                        is_default_purchase=unit_input.is_default_purchase,
                    )
                    session.add(unit)
                    session.flush()
                    if unit_input.barcode.strip():
                        self._insert_barcode(
                            session, product, unit, unit_input.barcode.strip(), is_primary=False
                        )
                else:
                    if unit.retail_price != unit_input.retail_price and not actor.can(
                        CATALOGUE_PRICE_CHANGE
                    ):
                        raise ValidationError("لا تملك صلاحية تغيير سعر البيع")
                    if unit.retail_price != unit_input.retail_price:
                        self._record_price_change(
                            session,
                            actor=actor,
                            product_id=product.id,
                            unit_id=unit.id,
                            old_price=unit.retail_price,
                            new_price=unit_input.retail_price,
                            reason=reason or "تعديل بيانات الصنف",
                        )
                        price_changed_units.append(unit)
                    unit.factor_to_base = unit_input.factor_to_base
                    unit.retail_price = unit_input.retail_price
                    unit.is_default_sale = unit_input.is_default_sale
                    unit.is_default_purchase = unit_input.is_default_purchase
                    if unit_input.barcode.strip():
                        self._ensure_barcode(session, product, unit, unit_input.barcode.strip())
            for changed_unit in price_changed_units:
                self._reprice_derived_units(
                    session,
                    actor=actor,
                    product=product,
                    reference_unit=changed_unit,
                    new_reference_price=changed_unit.retail_price,
                    reason=reason or "تعديل بيانات الصنف",
                )
            default_unit = session.scalar(
                select(ProductUnit).where(
                    ProductUnit.product_id == product.id, ProductUnit.is_default_sale.is_(True)
                )
            )
            product.retail_price = (
                default_unit.retail_price if default_unit is not None else data.retail_price
            )
            ingredient_rows: list[ProductIngredient] = []
            if data.update_ingredients:
                ingredient_rows = self._write_ingredients(session, product.id, data.ingredients)
                write_audit(
                    session,
                    actor=actor,
                    action="product.ingredients_update",
                    entity_type="product",
                    entity_uid=product.uid,
                    after={"ingredients": [_ingredient_summary(ingredient_rows)]}
                    if ingredient_rows
                    else {"ingredients": []},
                    reason=reason,
                )
            write_audit(
                session,
                actor=actor,
                action="product.update",
                entity_type="product",
                entity_uid=product.uid,
                before=before,
                after={
                    "name_ar": product.name_ar,
                    "retail_price": str(product.retail_price),
                    "route": product.route,
                    "pack_size": product.pack_size,
                    "atc_code": product.atc_code,
                    "registration_no": product.registration_no,
                    "storage_conditions": product.storage_conditions,
                    "tax_category": normalize_tax_category(product.tax_category),
                },
                reason=reason,
            )
            return product.id

    def set_ingredients(
        self,
        actor: Actor,
        product_id: int,
        ingredients: list[IngredientInput] | tuple[IngredientInput, ...],
    ) -> list[IngredientRow]:
        """Replace the active-ingredient list atomically.

        An empty list is a deliberate clear.  Duplicate ingredients with the same
        stored strength are rejected so a signature stays unambiguous.
        """
        require(actor, CATALOGUE_EDIT)
        with self._db.transaction() as session:
            product = session.get(Product, product_id)
            if product is None:
                raise NotFoundError("الصنف غير موجود")
            before = session.scalars(
                select(ProductIngredient)
                .where(ProductIngredient.product_id == product_id)
                .order_by(ProductIngredient.sort_order, ProductIngredient.id)
            ).all()
            before_summary = _ingredient_summary(before)
            rows = self._write_ingredients(session, product_id, ingredients)
            product.updated_at = utc_now_iso()
            write_audit(
                session,
                actor=actor,
                action="product.ingredients_update",
                entity_type="product",
                entity_uid=product.uid,
                before={"ingredients": [before_summary] if before_summary else []},
                after={"ingredients": [_ingredient_summary(rows)]} if rows else {"ingredients": []},
            )
            return [_ingredient_row(row) for row in rows]

    def generate_internal_barcode(
        self, actor: Actor, *, product_id: int, unit_id: int
    ) -> BarcodeRow:
        """Create a unique internal EAN-13 (``200`` prefix) for one package unit.

        The code is stored as ordinary text; printing labels is out of scope.
        """
        require(actor, CATALOGUE_EDIT)
        with self._db.transaction() as session:
            product = session.get(Product, product_id)
            unit = session.get(ProductUnit, unit_id)
            if product is None or unit is None or unit.product_id != product_id:
                raise NotFoundError("الصنف أو الوحدة غير موجودة")
            code = self._next_internal_code(session)
            barcode = self._insert_barcode(session, product, unit, code, is_primary=False)
            write_audit(
                session,
                actor=actor,
                action="barcode.generate_internal",
                entity_type="barcode",
                entity_uid=product.uid,
                after={"barcode": barcode.barcode, "product": product.name_ar},
            )
            return BarcodeRow(
                id=barcode.id,
                barcode=barcode.barcode,
                unit_id=unit.id,
                unit_name=unit.name_ar,
                symbology=barcode.symbology,
                is_primary=barcode.is_primary,
                catalog_source=barcode.catalog_source,
            )

    def set_product_active(self, actor: Actor, product_id: int, active: bool, reason: str) -> None:
        require(actor, CATALOGUE_EDIT)
        if not reason.strip():
            raise ValidationError("سبب تغيير حالة الصنف مطلوب")
        with self._db.transaction() as session:
            product = session.get(Product, product_id)
            if product is None:
                raise NotFoundError("الصنف غير موجود")
            product.is_active = active
            product.updated_at = utc_now_iso()
            write_audit(
                session,
                actor=actor,
                action="product.set_active",
                entity_type="product",
                entity_uid=product.uid,
                before={"is_active": not active},
                after={"is_active": active},
                reason=reason,
            )

    def add_unit(self, actor: Actor, product_id: int, data: UnitInput) -> int:
        require(actor, CATALOGUE_EDIT)
        derived = data.derived_from_unit_id is not None or data.sub_unit_count is not None
        if derived:
            if data.derived_from_unit_id is None or data.sub_unit_count is None:
                raise ValidationError("الوحدة الفرعية تحتاج الوحدة المرجعية وعدد الوحدات معًا")
            if isinstance(data.sub_unit_count, bool) or not isinstance(data.sub_unit_count, int):
                raise ValidationError("عدد الوحدات الفرعية يجب أن يكون عددًا صحيحًا")
            if data.sub_unit_count < 2:
                raise ValidationError("عدد الوحدات الفرعية يجب أن يكون 2 على الأقل")
        elif data.factor_to_base <= Quantity.zero():
            raise ValidationError("معامل التحويل يجب أن يكون أكبر من صفر")
        if not derived and data.retail_price < Money.zero():
            raise ValidationError("سعر الوحدة لا يكون سالبًا")
        with self._db.transaction() as session:
            product = session.get(Product, product_id)
            if product is None:
                raise NotFoundError("الصنف غير موجود")
            name = compact_text(data.name_ar)
            if not name:
                raise ValidationError("اسم الوحدة مطلوب")
            if (
                session.scalar(
                    select(ProductUnit).where(
                        ProductUnit.product_id == product_id,
                        ProductUnit.name_ar == name,
                    )
                )
                is not None
            ):
                raise ConflictError("اسم الوحدة مستخدم بالفعل لنفس الصنف")
            factor = data.factor_to_base
            retail_price = data.retail_price
            reference: ProductUnit | None = None
            if derived:
                assert data.derived_from_unit_id is not None
                assert data.sub_unit_count is not None
                reference = session.get(ProductUnit, data.derived_from_unit_id)
                if reference is None or reference.product_id != product_id:
                    raise NotFoundError("الوحدة المرجعية غير موجودة لهذا الصنف")
                factor, retail_price = derive_sub_unit(
                    reference.factor_to_base,
                    reference.retail_price,
                    data.sub_unit_count,
                )
                if factor <= Quantity.zero():
                    raise ValidationError(
                        "عدد الوحدات الفرعية كبير جدًا: معامل التحويل الناتج يساوي صفرًا"
                    )
            unit = ProductUnit(
                product_id=product_id,
                name_ar=name,
                factor_to_base=factor,
                retail_price=retail_price,
                is_default_sale=data.is_default_sale,
                is_default_purchase=data.is_default_purchase,
            )
            session.add(unit)
            session.flush()
            if data.barcode.strip():
                self._insert_barcode(session, product, unit, data.barcode.strip(), False)
            write_audit(
                session,
                actor=actor,
                action="product_unit.create",
                entity_type="product_unit",
                entity_uid=product.uid,
                after={
                    "name_ar": unit.name_ar,
                    "factor_to_base": str(unit.factor_to_base),
                    "retail_price": str(unit.retail_price),
                    "derived_from_unit": reference.name_ar if reference is not None else None,
                    "sub_unit_count": data.sub_unit_count if derived else None,
                },
            )
            return unit.id

    def ensure_sub_unit(
        self,
        actor: Actor,
        product_id: int,
        unit_name: str,
        count: int,
        *,
        reason: str = "",
    ) -> int:
        """Create a quick derived strip/tablet unit once and return its id.

        Designed for the point of sale: a cashier with ``SALES_CREATE`` may set
        up the strip/tablet count the first time it is needed, without access
        to the full catalogue editor.  Saving is permanent and idempotent; a
        later sale sees the ordinary derived unit and never asks again.
        """
        require_any(actor, (SALES_CREATE, CATALOGUE_EDIT))
        canonical = canonical_sub_unit_name(unit_name)
        if canonical is None:
            raise ValidationError("الوحدة السريعة المدعومة هي الشريط أو القرص فقط")
        if isinstance(count, bool) or not isinstance(count, int):
            raise ValidationError("عدد الوحدات الفرعية يجب أن يكون عددًا صحيحًا")
        if count < 2:
            raise ValidationError("عدد الوحدات الفرعية يجب أن يكون 2 على الأقل")
        with self._db.transaction() as session:
            product = session.get(Product, product_id)
            if product is None:
                raise NotFoundError("الصنف غير موجود")
            units = list(
                session.scalars(
                    select(ProductUnit).where(ProductUnit.product_id == product_id)
                ).all()
            )
            existing = next((unit for unit in units if unit.name_ar == canonical), None)
            if existing is not None:
                return existing.id
            reference = next((unit for unit in units if unit.is_default_sale), None)
            if reference is None or reference.name_ar == canonical:
                candidates = [unit for unit in units if unit.name_ar != canonical]
                reference = (
                    max(candidates, key=lambda unit: (unit.factor_to_base.amount, -unit.id))
                    if candidates
                    else None
                )
            if reference is None:
                raise ValidationError("لا توجد وحدة بيع مرجعية لاحتساب الوحدة الفرعية")
            factor, retail_price = derive_sub_unit(
                reference.factor_to_base,
                reference.retail_price,
                count,
            )
            if factor <= Quantity.zero():
                raise ValidationError(
                    "عدد الوحدات الفرعية كبير جدًا: معامل التحويل الناتج يساوي صفرًا"
                )
            unit = ProductUnit(
                product_id=product.id,
                name_ar=canonical,
                factor_to_base=factor,
                retail_price=retail_price,
                is_default_sale=False,
                is_default_purchase=False,
                catalog_source="local",
            )
            session.add(unit)
            session.flush()
            write_audit(
                session,
                actor=actor,
                action="product_unit.create",
                entity_type="product_unit",
                entity_uid=product.uid,
                after={
                    "name_ar": unit.name_ar,
                    "factor_to_base": str(unit.factor_to_base),
                    "retail_price": str(unit.retail_price),
                    "derived_from_unit": reference.name_ar,
                    "sub_unit_count": count,
                    "quick_setup": True,
                },
                reason=reason or "إعداد سريع لوحدة فرعية من شاشة البيع",
            )
            return unit.id

    def _reprice_derived_units(
        self,
        session: Session,
        *,
        actor: Actor,
        product: Product,
        reference_unit: ProductUnit,
        new_reference_price: Money,
        reason: str,
    ) -> list[tuple[ProductUnit, Money]]:
        """Recalculate local sub-units derived from a unit whose price changed."""
        units = list(
            session.scalars(
                select(ProductUnit).where(ProductUnit.product_id == product.id)
            ).all()
        )
        repriced: list[tuple[ProductUnit, Money]] = []
        for item in plan_derived_repricing(units, reference_unit, new_reference_price):
            candidate = item.unit
            candidate.retail_price = item.new_price
            self._record_price_change(
                session,
                actor=actor,
                product_id=product.id,
                unit_id=candidate.id,
                old_price=item.old_price,
                new_price=item.new_price,
                reason=f"إعادة حساب تلقائية من «{reference_unit.name_ar}»: {reason}",
            )
            write_audit(
                session,
                actor=actor,
                action="product_unit.reprice_derived",
                entity_type="product_unit",
                entity_uid=product.uid,
                before={"name_ar": candidate.name_ar, "retail_price": str(item.old_price)},
                after={
                    "name_ar": candidate.name_ar,
                    "retail_price": str(item.new_price),
                    "reference_unit": reference_unit.name_ar,
                    "sub_unit_count": item.sub_unit_count,
                },
                reason=reason,
            )
            repriced.append((candidate, item.old_price))
        return repriced

    def add_barcode(
        self,
        actor: Actor,
        *,
        product_id: int,
        unit_id: int,
        code: str,
        is_primary: bool = False,
    ) -> int:
        require(actor, CATALOGUE_EDIT)
        with self._db.transaction() as session:
            product = session.get(Product, product_id)
            unit = session.get(ProductUnit, unit_id)
            if product is None or unit is None or unit.product_id != product_id:
                raise NotFoundError("الصنف أو الوحدة غير موجودة")
            barcode = self._insert_barcode(session, product, unit, code.strip(), is_primary)
            write_audit(
                session,
                actor=actor,
                action="barcode.create",
                entity_type="barcode",
                entity_uid=product.uid,
                after={"barcode": barcode.barcode, "product": product.name_ar},
            )
            return barcode.id

    def update_barcode(
        self,
        actor: Actor,
        barcode_id: int,
        *,
        code: str,
        unit_id: int,
        is_primary: bool,
    ) -> int:
        require(actor, CATALOGUE_EDIT)
        with self._db.transaction() as session:
            barcode = session.get(Barcode, barcode_id)
            if barcode is None:
                raise NotFoundError("الباركود غير موجود")
            unit = session.get(ProductUnit, unit_id)
            if unit is None or unit.product_id != barcode.product_id:
                raise ValidationError("الوحدة لا تنتمي لهذا الصنف")
            try:
                parsed = parse_barcode(code)
            except BarcodeError as exc:
                raise ValidationError(str(exc)) from exc
            duplicate = session.scalar(
                select(Barcode).where(Barcode.barcode == parsed.value, Barcode.id != barcode_id)
            )
            if duplicate is not None:
                other = session.get(Product, duplicate.product_id)
                raise ConflictError(
                    f"الباركود مرتبط بالفعل بالصنف: {other.name_ar if other else ''}"
                )
            before = barcode.barcode
            barcode.barcode = parsed.value
            barcode.unit_id = unit_id
            barcode.symbology = parsed.symbology.value
            barcode.is_primary = is_primary
            if is_primary:
                for barcode_row in session.scalars(
                    select(Barcode).where(
                        Barcode.product_id == barcode.product_id, Barcode.id != barcode_id
                    )
                ).all():
                    barcode_row.is_primary = False
            product = session.get(Product, barcode.product_id)
            write_audit(
                session,
                actor=actor,
                action="barcode.update",
                entity_type="barcode",
                entity_uid=product.uid if product else "",
                before={"barcode": before},
                after={"barcode": barcode.barcode},
            )
            return barcode.id

    def delete_barcode(self, actor: Actor, barcode_id: int, reason: str) -> None:
        require(actor, CATALOGUE_EDIT)
        if not reason.strip():
            raise ValidationError("سبب حذف الباركود مطلوب")
        with self._db.transaction() as session:
            barcode = session.get(Barcode, barcode_id)
            if barcode is None:
                raise NotFoundError("الباركود غير موجود")
            product = session.get(Product, barcode.product_id)
            write_audit(
                session,
                actor=actor,
                action="barcode.delete",
                entity_type="barcode",
                entity_uid=product.uid if product else "",
                before={"barcode": barcode.barcode},
                reason=reason,
            )
            session.delete(barcode)

    def change_price(
        self,
        actor: Actor,
        *,
        product_id: int,
        unit_id: int,
        new_price: Money,
        reason: str,
    ) -> None:
        require(actor, CATALOGUE_PRICE_CHANGE)
        if not reason.strip():
            raise ValidationError("سبب تغيير السعر مطلوب")
        if new_price < Money.zero():
            raise ValidationError("السعر لا يكون سالبًا")
        with self._db.transaction() as session:
            product = session.get(Product, product_id)
            unit = session.get(ProductUnit, unit_id)
            if product is None or unit is None or unit.product_id != product_id:
                raise NotFoundError("الصنف أو الوحدة غير موجودة")
            old_price = unit.retail_price
            unit.retail_price = new_price
            self._record_price_change(
                session,
                actor=actor,
                product_id=product_id,
                unit_id=unit_id,
                old_price=old_price,
                new_price=new_price,
                reason=reason,
            )
            if old_price != new_price:
                self._reprice_derived_units(
                    session,
                    actor=actor,
                    product=product,
                    reference_unit=unit,
                    new_reference_price=new_price,
                    reason=reason,
                )
            if unit.is_default_sale:
                product.retail_price = new_price
            product.updated_at = utc_now_iso()
            write_audit(
                session,
                actor=actor,
                action="product.price_change",
                entity_type="product",
                entity_uid=product.uid,
                before={"price": str(old_price)},
                after={"price": str(new_price)},
                reason=reason,
            )

    def list_categories(self, actor: Actor) -> list[tuple[int, str]]:
        require(actor, CATALOGUE_READ)
        with self._db.read() as session:
            return [
                (category.id, category.name_ar)
                for category in session.scalars(
                    select(Category).where(Category.is_active.is_(True)).order_by(Category.name_ar)
                ).all()
            ]

    def create_category(self, actor: Actor, name: str) -> int:
        require(actor, CATALOGUE_EDIT)
        name = compact_text(name)
        if not name:
            raise ValidationError("اسم التصنيف مطلوب")
        with self._db.transaction() as session:
            if session.scalar(select(Category).where(Category.name_ar == name)) is not None:
                raise ConflictError("التصنيف موجود بالفعل")
            category = Category(name_ar=name, is_active=True)
            session.add(category)
            session.flush()
            write_audit(
                session,
                actor=actor,
                action="category.create",
                entity_type="category",
                entity_uid=str(category.id),
                after={"name": name},
            )
            return category.id

    def list_manufacturers(self, actor: Actor) -> list[tuple[int, str]]:
        require(actor, CATALOGUE_READ)
        with self._db.read() as session:
            return [
                (manufacturer.id, manufacturer.name)
                for manufacturer in session.scalars(
                    select(Manufacturer)
                    .where(Manufacturer.is_active.is_(True))
                    .order_by(Manufacturer.name)
                ).all()
            ]

    def create_manufacturer(self, actor: Actor, name: str, country: str = "") -> int:
        require(actor, CATALOGUE_EDIT)
        name = compact_text(name)
        if not name:
            raise ValidationError("اسم الشركة مطلوب")
        with self._db.transaction() as session:
            if session.scalar(select(Manufacturer).where(Manufacturer.name == name)) is not None:
                raise ConflictError("الشركة موجودة بالفعل")
            manufacturer = Manufacturer(name=name, country=compact_text(country), is_active=True)
            session.add(manufacturer)
            session.flush()
            write_audit(
                session,
                actor=actor,
                action="manufacturer.create",
                entity_type="manufacturer",
                entity_uid=str(manufacturer.id),
                after={"name": name},
            )
            return manufacturer.id

    # -------------------------------------------------------------- internals
    @staticmethod
    def _parse_ingredient_inputs(
        ingredients: list[IngredientInput] | tuple[IngredientInput, ...],
    ) -> list[tuple[str, Strength]]:
        parsed: list[tuple[str, Strength]] = []
        seen: set[tuple[object, ...]] = set()
        for item in ingredients:
            name = compact_text(item.name)
            if not name:
                raise ValidationError("اسم المادة الفعالة مطلوب")
            normalized = normalize_ingredient(name)
            if not normalized:
                raise ValidationError("اسم المادة الفعالة غير صالح")
            try:
                strength = parse_strength(item.strength)
            except DrugDataError as exc:
                raise ValidationError(f"{name}: {exc}") from exc
            key: tuple[object, ...] = (normalized, *_strength_storage_key(strength))
            if key in seen:
                raise ConflictError(f"المادة الفعالة مكررة بنفس التركيز: {name}")
            seen.add(key)
            parsed.append((name, strength))
        return parsed

    def _write_ingredients(
        self,
        session: Session,
        product_id: int,
        inputs: list[IngredientInput] | tuple[IngredientInput, ...],
    ) -> list[ProductIngredient]:
        parsed = self._parse_ingredient_inputs(inputs)
        session.execute(delete(ProductIngredient).where(ProductIngredient.product_id == product_id))
        rows: list[ProductIngredient] = []
        created_at = utc_now_iso()
        for index, (name, strength) in enumerate(parsed):
            row = ProductIngredient(
                product_id=product_id,
                name=name,
                normalized_name=normalize_ingredient(name),
                strength_value=_to_scaled(strength.value),
                strength_unit=strength.unit,
                per_quantity=(
                    None if strength.per_quantity is None else _to_scaled(strength.per_quantity)
                ),
                per_unit=strength.per_unit,
                sort_order=index,
                created_at=created_at,
            )
            session.add(row)
            rows.append(row)
        session.flush()
        return rows

    @staticmethod
    def _signature(product: Product, rows: Sequence[ProductIngredient]) -> DrugSignature:
        return build_signature(
            form=product.form,
            route=product.route,
            ingredients=[
                IngredientSpec(name=row.name, strength=_strength_from_row(row)) for row in rows
            ],
        )

    def _ingredient_summary_map(self, session: Session, product_ids: list[int]) -> dict[int, str]:
        if not product_ids:
            return {}
        grouped: dict[int, list[ProductIngredient]] = {}
        for row in session.scalars(
            select(ProductIngredient)
            .where(ProductIngredient.product_id.in_(product_ids))
            .order_by(
                ProductIngredient.product_id,
                ProductIngredient.sort_order,
                ProductIngredient.id,
            )
        ).all():
            grouped.setdefault(row.product_id, []).append(row)
        return {product_id: _ingredient_summary(rows) for product_id, rows in grouped.items()}

    def _next_internal_code(self, session: Session) -> str:
        rows = session.scalars(select(Barcode.barcode).where(Barcode.barcode.like("200%"))).all()
        used = {row for row in rows if len(row) == 13 and row.isdigit()}
        serial = 1
        while True:
            body = f"200{serial:09d}"
            code = body + ean13_check_digit(body)
            if code not in used:
                return code
            serial += 1

    def _validate_product_input(self, data: ProductInput) -> None:
        if not compact_text(data.name_ar):
            raise ValidationError("اسم الصنف بالعربية مطلوب")
        if data.retail_price < Money.zero():
            raise ValidationError("سعر البيع لا يكون سالبًا")
        if data.min_stock < Quantity.zero():
            raise ValidationError("حد إعادة الطلب لا يكون سالبًا")
        for unit in data.units:
            if not compact_text(unit.name_ar):
                raise ValidationError("اسم الوحدة مطلوب")
            if unit.factor_to_base <= Quantity.zero():
                raise ValidationError("معامل التحويل يجب أن يكون أكبر من صفر")
            if unit.retail_price < Money.zero():
                raise ValidationError("سعر الوحدة لا يكون سالبًا")
            if unit.barcode.strip():
                try:
                    parse_barcode(unit.barcode)
                except BarcodeError as exc:
                    raise ValidationError(str(exc)) from exc

    def _insert_barcode(
        self, session: Session, product: Product, unit: ProductUnit, code: str, is_primary: bool
    ) -> Barcode:
        try:
            parsed = parse_barcode(code)
        except BarcodeError as exc:
            raise ValidationError(str(exc)) from exc
        existing = session.scalar(select(Barcode).where(Barcode.barcode == parsed.value))
        if existing is not None:
            other = session.get(Product, existing.product_id)
            raise ConflictError(
                f"الباركود {parsed.value} مرتبط بالفعل بالصنف: "
                f"{other.name_ar if other else 'صنف آخر'}"
            )
        if is_primary:
            for barcode_row in session.scalars(
                select(Barcode).where(Barcode.product_id == product.id)
            ).all():
                barcode_row.is_primary = False
        barcode = Barcode(
            barcode=parsed.value,
            product_id=product.id,
            unit_id=unit.id,
            symbology=parsed.symbology.value,
            is_primary=is_primary,
            created_at=utc_now_iso(),
        )
        session.add(barcode)
        session.flush()
        return barcode

    def _ensure_barcode(
        self, session: Session, product: Product, unit: ProductUnit, code: str
    ) -> None:
        try:
            parsed = parse_barcode(code)
        except BarcodeError as exc:
            raise ValidationError(str(exc)) from exc
        existing = session.scalar(select(Barcode).where(Barcode.barcode == parsed.value))
        if existing is not None:
            if existing.product_id != product.id or existing.unit_id != unit.id:
                other = session.get(Product, existing.product_id)
                raise ConflictError(
                    f"الباركود {parsed.value} مرتبط بالفعل بالصنف: "
                    f"{other.name_ar if other else 'صنف آخر'}"
                )
            return
        session.add(
            Barcode(
                barcode=parsed.value,
                product_id=product.id,
                unit_id=unit.id,
                symbology=parsed.symbology.value,
                is_primary=False,
                created_at=utc_now_iso(),
            )
        )

    def _record_price_change(
        self,
        session: Session,
        *,
        actor: Actor,
        product_id: int,
        unit_id: int,
        old_price: Money,
        new_price: Money,
        reason: str,
    ) -> None:
        session.add(
            ProductPriceHistory(
                product_id=product_id,
                unit_id=unit_id,
                old_price=old_price,
                new_price=new_price,
                changed_by=actor.user_id,
                changed_at=utc_now_iso(),
                reason=reason,
            )
        )

    def barcode_symbology_options(self, actor: Actor) -> list[tuple[str, str]]:
        require(actor, CATALOGUE_READ)
        return [(item.value, item.value) for item in BarcodeSymbology]

    def today(self) -> str:
        return self._clock.today().isoformat()

    @staticmethod
    def validate_manual_barcode(value: str) -> str:
        try:
            return validate_barcode(value)
        except BarcodeError as exc:
            raise ValidationError(str(exc)) from exc

    def low_stock_count(self, actor: Actor) -> int:
        """Count products whose *sellable* balance is at or below reorder level.

        Expired or quarantined physical stock must not hide a real shortage.
        """
        require(actor, REPORTS_VIEW)
        today = self._clock.today().isoformat()
        sellable = (
            select(
                Batch.product_id.label("product_id"),
                func.coalesce(func.sum(Batch.qty_on_hand_base), 0).label("sellable"),
            )
            .where(sellable_condition(today))
            .group_by(Batch.product_id)
            .subquery()
        )
        with self._db.read() as session:
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(Product)
                    .outerjoin(sellable, sellable.c.product_id == Product.id)
                    .where(
                        Product.is_active.is_(True),
                        Product.min_stock_base > Quantity.zero(),
                        func.coalesce(sellable.c.sellable, 0) <= Product.min_stock_base,
                    )
                )
                or 0
            )

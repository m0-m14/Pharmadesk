# Phase 6A — تحليل الموردين والمستحقات قبل التنفيذ

| البيان | القيمة |
|---|---|
| الملف | `docs/PHASE_6A_ANALYSIS.md` |
| التاريخ | 2026-11-13 |
| النطاق | الموردون، فواتير الشراء، مدفوعات الموردين، المرتجعات، كشف الحساب، أعمار الديون، Sidebar |
| الحالة | تقرير تحليل قبل الكود — لم يُعدَّل أي كود بعد |

> هذا التقرير يكمل `ARCHITECTURE.md` §10.4 و`OPEN_DECISIONS.md` ولا يستبدلهما.
> كل ما هو مذكور هنا مبني على فحص الملفات الفعلية في نسخة المشروع الحالية.

## 1. الملفات والجداول والخدمات الموجودة

### 1.1 جداول قاعدة البيانات

| الجدول | الحقول الفعلية الآن | ملاحظات |
|---|---|---|
| `suppliers` | `id, uid, name UNIQUE, phone, address, tax_id NULL, opening_balance, balance, is_active, created_at` | لا يوجد `notes` |
| `purchase_invoices` | `uid, doc_no, supplier_id, supplier_invoice_no, invoice_date, subtotal, discount_total, tax_total, total, paid_total, status, posted_by/at, notes, created_at` | لا يوجد `due_date` ولا `paid_at_purchase` |
| `purchase_items` | `product_id, unit_id, factor, qty_units, qty_base, unit_cost_base, line_discount, line_total, batch_no, expiry_date, batch_id` | مرتبط فعليًا بالتشغيلات |
| `supplier_ledger` | `uid, supplier_id, ts, business_date, entry_type, debit, credit, ref_type, ref_id, user_id, notes` | Append-only، `balance` ذاكرة تخزين |
| `supplier_payments` | `uid, supplier_id, amount, method, shift_id, ts, user_id, notes` | لا `reference` ولا `business_date` ولا حالة عكس |
| `supplier_payment_allocations` | `payment_id, invoice_id, amount` | تخصيص واحد لكل فاتورة في الدفعة (لا قيد UNIQUE) |
| `purchase_returns` | `invoice_id, supplier_id, ts, total, reason, user_id, status` | مرتبط بالفاتورة الأصلية |
| `purchase_return_items` | `return_id, purchase_item_id, batch_id, qty_base, unit_cost_base, total` | الحد التراكمي مطبق في الخدمة |

### 1.2 الخدمات والواجهات

| الملف | الموجود فعليًا |
|---|---|
| `application/purchasing_service.py` | `list_suppliers`, `create_supplier`, `update_supplier`, `list_invoices`, `get_invoice`, `create_purchase`, `update_draft`, `post_invoice`, `create_return`, `pay_supplier`, `supplier_statement`, `supplier_balance_equals_ledger` |
| `ui/pages/suppliers.py` | جدول موردين + Dialog مورد + Dialog سداد + Dialog كشف حساب بسيط |
| `ui/pages/purchases.py` | إنشاء/تعديل/ترحيل/تفاصيل/مرتجع + زر سداد يفتح Dialog السداد |
| `application/cash_service.py` | `open_shift`, `record_cash_movement`, الوردية والخزينة |
| `application/permissions.py` | `PURCHASES_POST`, `PURCHASES_RETURN`, `PURCHASES_READ`, `CASH_MOVEMENT`, `REPORTS_COST` |
| `infrastructure/persistence/migrations.py` | v1→v2 (جداول الجرد) فقط، `CURRENT_SCHEMA_VERSION = 2` |
| `ui/main_window.py` | Sidebar ثابت العرض (`setFixedWidth(250)`) بلا فتح/إغلاق |

## 2. دورة العمل الحالية لفاتورة الشراء

1. `create_purchase` ينشئ `purchase_invoices` بحالة `draft`، ويحسب صافي البنود ثم يوزّع خصم الفاتورة تناسبيًا (INV-A-02)، ويحفظ البنود.
2. `auto_post=True` يستدعي `_post` داخل نفس المعاملة:
   - يتحقق من وجود رقم تشغيلة لكل بند.
   - ينشئ/يحدّث `batches`، ويسوي العجز إن وجد، ويطبق `apply_stock_delta` بحركة `purchase`.
   - يعيد حساب WAC من الكمية الموجبة والتكلفة الجديدة.
   - يحوّل الفاتورة إلى `posted` ويضيف **إجمالي الفاتورة كاملًا** كمدين في `supplier_ledger` ويزيد `suppliers.balance`.
3. المرتجع `create_return`:
   - يتطلب فاتورة `posted`.
   - يتحقق تراكميًا من عدم تجاوز الكميات المستلمة (INV-A-01)، ومن كمية التشغيلة المتاحة.
   - يخصم المخزون ويضيف `PurchaseReturnItem`، ويخصم `purchase_return.total` كدائن من المورد.
4. السداد `pay_supplier`:
   - يتطلب `CASH_MOVEMENT` فقط.
   - يرفض مبلغًا أكبر من `supplier.balance`.
   - يوزّع تلقائيًا FIFO على أقدم الفواتير المفتوحة.
   - يقيّد النقدي بوردية مفتوحة ويسجل حركة خزينة خارجة.
   - لا يعكس ولا يخصّص يدويًا، ولا يمنع تكرار الضغط.

## 3. الثغرات والمخاطر الفعلية

### 3.1 ثغرات وظيفية

| # | الثغرة | الأثر |
|---|---|---|
| G1 | لا `due_date` على الفاتورة | لا يمكن حساب أعمار الديون من الاستحقاق |
| G2 | لا `paid_at_purchase` | «المدفوع عند الشراء» غير مميز عن السداد اللاحق |
| G3 | `paid_total` لا يعتبر المرتجعات | بعد مرتجع قد يظل المتبقي على الفاتورة ويُسدَّد فيتضاعف الرصيد الدائن |
| G4 | لا تخصيص يدوي | FIFO إجباري؛ لا يمكن تخصيص دفعة لفاتورة بعينها |
| G5 | لا دفعة غير موزعة | أي مبلغ زائد يُرفض؛ لا رصيد دائن صريح |
| G6 | لا عكس دفعة | لا تصحيح موثق؛ الحذف ممنوع أصلًا |
| G7 | لا `reference` ولا `status` للدفعة | لا مرجع بنكي ولا تمييز الملغاة |
| G8 | لا idempotency | إعادة الضغط قد تنشئ دفعتين |
| G9 | كشف الحساب بلا فلاتر ولا رصيد افتتاحي | لا يصلح للطباعة/التدقيق لفترة |
| G10 | لا أعمار ديون للموردين | لا متابعة للمتأخرات |
| G11 | لا صلاحية خاصة بعكس الدفع/تصدير الكشف | فصل واجبات ناقص |
| G12 | Sidebar ثابت | لا يستفيد من مساحة الشاشات الصغيرة |

### 3.2 نقاط سلامة قائمة يجب الحفاظ عليها

- `supplier_ledger` و`audit_log` و`stock_movements` و`cash_movements` Append-only.
- `suppliers.balance` يجب أن يساوي مجموع الدفتر (يوجد `supplier_balance_equals_ledger`).
- لا `float` في أي مسار مالي؛ `MoneyType` يخزن وحدات صحيحة.
- WAC وCOGS لا يُمسان بأي سداد أو كشف.
- حركة الخزينة تُسجَّل فقط عند خروج/دخول نقد فعلي.
- الفاتورة الآجلة لا تنشئ حركة خزينة.
- الترحيل يتم داخل `db.transaction()` واحد.
- الصلاحيات تُفرض في الخدمة لا في الواجهة.

## 4. التعارض مع قرارات سابقة

| القرار | الحالة | ما نفعله في 6A |
|---|---|---|
| OD-29 `credit.overpayment_policy="reject"` للعملاء | محسوم للعملاء | **لا نغيّره**. سياسة الموردين الجديدة (رصيد دائن) مستقلة ولا تمس العميل |
| OD-34 جزء غير مخصص من سداد المورد | مفتوح | متطلب 6A الصريح يجعله **رصيدًا دائنًا** للمورد. نسجّله كقرار Phase 6A ولا نمس WAC/COGS |
| OD-39 ضريبة الشراء في التكلفة | مفتوح | نُبقي السلوك الحالي: الضريبة في إجمالي الفاتورة وليست في تكلفة الاقتناء. لا تغيير |
| OD-17/OD-21/OD-30 (WAC/COGS) | مفتوحة/مؤجلة | لا تغيير في أي حساب تكلفة أو ربح |
| OD-02 إيصال | لا علاقة | لا تغيير |
| `ARCHITECTURE` §10.4 | مرجع | نضيف حقولًا إضافية فقط، والدفتر يبقى المصدر |

**قرار Phase 6A المطلوب اعتماده لاحقًا:** «الجزء غير المخصص من دفعة المورد يظل رصيدًا دائنًا له، ويظهر في كشف الحساب، ولا يُسوَّى تلقائيًا على فاتورة». التنفيذ يتبعه، وأي تغيير مستقبلي يحتاج قرارًا صريحًا.

## 5. التصميم المقترح

### 5.1 المخطط (Schema v3 — إضافي فقط)

- `suppliers.notes TEXT NOT NULL DEFAULT ''`.
- `purchase_invoices.due_date VARCHAR(10) NULL`.
- `purchase_invoices.paid_at_purchase INTEGER NOT NULL DEFAULT 0`.
- `supplier_payments.business_date VARCHAR(10) NOT NULL DEFAULT ''` مع تعبئة تاريخية من `ts`.
- `supplier_payments.reference VARCHAR(80) NOT NULL DEFAULT ''`.
- `supplier_payments.status VARCHAR(20) NOT NULL DEFAULT 'posted'`.
- `supplier_payments.idempotency_key VARCHAR(120) NULL` + فهرس فريد جزئي.
- `supplier_payments.reversed_at/reversed_by/reversal_reason`.
- فهارس: `(supplier_id, business_date)` و`purchase_invoices(due_date)`.

كلها `ALTER TABLE ... ADD COLUMN` أو `CREATE INDEX`؛ لا إعادة كتابة صفوف تاريخية، ولا حذف.

### 5.2 الحساب المالي

- **المتبقي على الفاتورة** = `max(0, total - paid_total - sum(returns.total))`.
- **حالة السداد** تُشتق: `paid` إن كان المتبقي صفرًا، `partial` إن دُفع جزء، `unpaid` إن لم يُدفع.
- **حالة الإرجاع** تُشتق: `none/partial/full` من مجموع المرتجعات.
- **رصيد المورد** يبقى مجموع الدفتر: مدين (فواتير + عكس دفعة) − دائن (مدفوعات + مرتجعات).
- الرصيد السالب يعني **رصيدًا دائنًا** للمورد.
- الدفعة تُنشئ قيدًا دائنًا بكامل مبلغها، والتخصيصات لا تغيّر الدفتر (هي تفصيل للفاتورة فقط).
- العكس: حالة الدفعة `reversed` + قيد مدين جديد + إرجاع `paid_total` للفواتير + عكس حركة الخزينة إن كانت نقدية. لا حذف.
- «المدفوع عند الشراء» يُسجَّل كدفعة فعلية `SupplierPayment` مع تخصيص للفاتورة، وحركة خزينة إن كانت نقدية.
- مفتاح idempotency يمنع الدفعة المكررة عند إعادة الضغط.
- كل عمليات السداد/العكس/المرتجع داخل معاملة واحدة.

### 5.3 الواجهة

- `SuppliersPage` تصبح Master-Detail:
  - قائمة موردين يسار/يمين حسب RTL.
  - بطاقة ملخص: الرصيد، إجمالي المشتريات، إجمالي المدفوعات، إجمالي المرتجعات، آخر حركة.
  - تبويبات: الفواتير / المدفوعات / كشف الحساب.
  - أزرار: مورد جديد، تعديل، تسجيل دفعة، فاتورة شراء، تصدير/طباعة الكشف.
- `SupplierPaymentDialog`: مبلغ + طريقة + مرجع + ملاحظات + جدول الفواتير المفتوحة مع تخصيص يدوي وزر اقتراح FIFO.
- `StatementDialog`: فترة + نوع الحركة + رصيد افتتاحي + تصدير CSV.
- شاشة المشتريات تعرض تاريخ الاستحقاق والمتبقي وحالة السداد.
- Sidebar بثلاث حالات (Expanded/Compact/Hidden) مع زر، اختصار `Ctrl+B`، Tooltips عربية، وحفظ `ui.sidebar.mode`.

### 5.4 الصلاحيات الجديدة

| الصلاحية | ADMIN | PHARMACIST | ACCOUNTANT | STOREKEEPER | CASHIER |
|---|---|---|---|---|---|
| `suppliers.payment.create` | ✓ | ✓ | ✓ | — | — |
| `suppliers.payment.reverse` | ✓ | — | — | — | — |
| `suppliers.statement.export` | ✓ | ✓ | ✓ | — | — |

- إنشاء/تعديل المورد يبقى تحت `purchases.post` (أقل تغيير).
- عرض الموردين والأرصدة والكشف يبقى تحت `purchases.read` / `reports.cost`.
- السداد النقدي يتطلب أيضًا `cash.movement` ووردية مفتوحة؛ التحويل/البطاقة لا يحتاجان خزينة.

## 6. خطة الاختبار

1. 20 سيناريو مالي مطلوب في `tests/integration/test_purchasing_payables.py`.
2. ترحيل v2→v3 وrollback في اختبار مستقل.
3. واجهة الموردين والـSidebar في `tests/integration/test_suppliers_ui.py`.
4. سيناريو صيدلية عملي ببيانات اختبار معلّمة في `tests/integration/test_pharmacy_operation_scenario.py`.
5. تشغيل المجموعة الكاملة + Ruff + mypy + format.

## 7. حدود معروفة

- لا يوجد جهاز Barcode Scanner فعلي؛ الاختبار يستخدم `ScanAssembler`/`simulate_scan` كـKeyboard Wedge.
- لا مصادر طبية موثوقة متاحة داخل بيئة التنفيذ؛ بيانات الأدوية في السيناريو العملي **اصطناعية ومعلّمة للاختبار**، ولا تُنسب لجرعات أو تحذيرات.
- الطباعة تُنفَّذ عبر `QtPrintSupport`، والتصدير عبر CSV كما في تقارير النظام.

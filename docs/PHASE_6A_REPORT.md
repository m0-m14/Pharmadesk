# Phase 6A — تقرير تنفيذ إدارة الموردين والمستحقات

| البيان | القيمة |
|---|---|
| الملف | `docs/PHASE_6A_REPORT.md` |
| التاريخ | 2026-11-14 |
| النطاق | حساب المورد، فواتير الشراء، المدفوعات والتخصيص والعكس، المرتجعات، كشف الحساب، أعمار الديون، Sidebar ثلاثي الحالات |
| الحالة | منفَّذ ومختبر — **متوقف للمراجعة قبل Phase 6B** |
| المشروع | `D:\سيستم الصيدليه` (بدون Git، بدون Installer/EXE، بدون تكامل خارجي) |

> هذا التقرير يوثّق ما نُفِّذ فعليًا. تقرير الاختبار العملي المستقل في
> `docs/PHASE_6A_PRACTICAL_TEST_REPORT.md`، والتحليل السابق في
> `docs/PHASE_6A_ANALYSIS.md`.

---

## 1. ملخص تنفيذي

اكتملت Phase 6A: أصبح لكل مورد حساب مالي كامل يمكن تدقيقه من الفاتورة حتى كشف
الحساب، مع مدفوعات موردين قابلة للتخصيص اليدوي (مفرد ومتعدد)، ودفعات غير مخصصة
تظهر كرصيد دائن، وعكس موثّق بدل الحذف، ومرتجعات مرتبطة بالفاتورة بحدود تراكمية،
وكشف حساب زمني برصيد افتتاحي ومتحرك وفلاتر وتصدير/طباعة، وتقرير أعمار ديون
بخمس سلال. أُضيف Sidebar بثلاث حالات مع حفظ الحالة واختصار `Ctrl+B`، دون كسر
شاشة البيع أو المشتريات أو المخزون أو الخزينة.

أثناء اختبار الواجهة اكتُشب وأُصلح خلل جذري سابق في Qt 6.12: `selectRow()` لا
تعمل إطلاقًا تحت `LayoutDirection.RightToLeft`، ما كان يجعل اختيار الصفوف في كل
الصفحات غير موثوق. أُضيف مساعد `select_table_row()` واستُبدلت كل الاستدعاءات في
شاشات البيع والأصناف والمشتريات والمرتجعات والجرد والموردين.

**النتيجة النهائية:** `589` اختبارًا ناجحًا، `ruff check` نظيف،
`ruff format --check` نظيف (136 ملفًا)، و`mypy src` نظيف (78 ملفًا).

---

## 2. النطاق المنفَّذ وما لم يُنفَّذ

### 2.1 منفَّذ

- حساب مورد كامل: ملاحظات، رصيد افتتاحي، رصيد حالي، إجمالي مشتريات/مدفوعات/
  مرتجعات، عدد فواتير مفتوحة، متأخر السداد، آخر حركة.
- فاتورة شراء: خصم رأسي، صافي، مدفوع عند الشراء (نقدي/تحويل/…)، متبقٍ، تاريخ
  استحقاق، رقم فاتورة المورد، حالة سداد مشتقة، حالة إرجاع مشتقة.
- مدفوعات موردين: طرق `cash/card/transfer/cheque/wallet`، مرجع، ملاحظات،
  تاريخ أعمال، وردية للسداد النقدي، تخصيص يدوي مفرد/متعدد، اقتراح FIFO مساعد،
  جزء غير مخصص = رصيد دائن، مفتاح idempotency لمنع التكرار.
- عكس الدفعة: للمدير فقط، حالة `reversed` + قيد مدين جديد + إرجاع `paid_total`
  للفواتير + عكس حركة الخزينة، بلا حذف.
- مرتجعات شراء: مرتبطة بالفاتورة والبنود، بحدود تراكمية، تخفض المتبقي والمخزون
  ورصيد المورد.
- كشف حساب زمني: رصيد افتتاحي، مدين/دائن، رصيد متحرك، فلاتر فترة ونوع، تصدير
  CSV، طباعة، وتصدير مقيّد بصلاحية.
- أعمار ديون: غير مستحق، 1–30، 31–60، 61–90، أكثر من 90، مع أساس الحساب
  (`due_date` أو `invoice_date` أو `mixed`).
- صفحة موردين Master-Detail بثلاثة تبويبات، وحوارات السداد/الكشف/الأعمار،
  وأزرار مرتبطة بالصلاحيات ورسائل عربية وتأكيدات للعمليات المالية.
- Sidebar: Expanded 250 / Compact 68 / Hidden 0، زر و`Ctrl+B`، Tooltips عربية،
  حركة انتقالية، حفظ `ui.sidebar.mode`، وعدم تأثر التنقل أو الباركود.

### 2.2 غير منفَّذ (خارج 6A)

- لم تُبدأ Phase 6B.
- لا Installer/EXE ولا Git ولا أي تكامل خارجي.
- لا تغيير في WAC/COGS أو تقييم المخزون أو ضرائب الشراء (OD-39 كما هو).
- لا تغيير في سياسة العميل `credit.overpayment_policy="reject"` (OD-29).
- لا شاشة طباعة مخصصة جديدة؛ الطباعة عبر `QtPrintSupport` كما في بقية النظام.

---

## 3. القرارات المحاسبية والوظيفية

| القرار | التنفيذ الفعلي |
|---|---|
| خدمة واحدة | تم توسيع `PurchasingService` بدل إنشاء خدمة موردين مكررة |
| المتبقي على الفاتورة | `max(0, total - paid_total - مجموع المرتجعات)` |
| حالة السداد | مشتقة: `unpaid / partial / paid` |
| حالة الإرجاع | مشتقة: `none / partial / full` |
| رصيد المورد | مجموع الدفتر: مدين (فواتير + عكس دفعة) − دائن (مدفوعات + مرتجعات) |
| الدفعة غير المخصصة | تظل دائنًا صريحًا؛ تظهر `unallocated_total` في سطر الدفعة وفي الكشف. `credit_balance` يظهر عندما يتجاوز إجمالي المسدد إجمالي الفواتير (رصيد سالب) |
| التخصيص | يدوي افتراضيًا؛ `auto_allocate=True` اقتراح FIFO مساعد فقط |
| العكس | حالة + قيد جديد + إرجاع الفواتير + عكس الخزينة؛ لا حذف |
| المدفوع عند الشراء | دفعة فعلية `SupplierPayment` مع تخصيص للفاتورة وحركة خزينة إن كانت نقدية، وتتطلب وردية |
| تكلفة المرتجع | `unit_cost_base` بعد توزيع خصم الفاتورة (مُختبر: فاتورة 260 بخصم 20، إرجاع 50 وحدة = 65.00) |
| التاريخ | `business_date` لكل دفعة، وحركة الخزينة بتاريخ الوردية/الأعمال، مع `ClockGuard` |
| التكرار | فهرس فريد جزئي على `idempotency_key` عند وجوده |

**ملاحظة شفافية:** الدفعة غير المخصصة تُخفّض صافي رصيد المورد فورًا (لأن الرصيد
صافي مدين/دائن)، ويظل تفصيلها (`allocated` / `unallocated`) محفوظًا. لا تُسوَّى
تلقائيًا على فاتورة، ولا تُفقد. هذا هو السلوك المختبَر في
`test_unallocated_remainder_is_supplier_credit` وسيناريو اليوم (خطوة 12).

---

## 4. قاعدة البيانات والإصدار v3

`CURRENT_SCHEMA_VERSION = 3`، والترقية **إضافية فقط**:

### 4.1 الأعمدة

| الجدول | العمود | النوع/الافتراضي |
|---|---|---|
| `suppliers` | `notes` | `TEXT NOT NULL DEFAULT ''` |
| `purchase_invoices` | `due_date` | `VARCHAR(10) NULL` |
| `purchase_invoices` | `paid_at_purchase` | `INTEGER NOT NULL DEFAULT 0` |
| `purchase_invoices` | `paid_at_purchase_method` | `VARCHAR(20) NOT NULL DEFAULT 'cash'` |
| `purchase_invoices` | `paid_at_purchase_reference` | `VARCHAR(80) NOT NULL DEFAULT ''` |
| `supplier_payments` | `business_date` | `VARCHAR(10) NOT NULL DEFAULT ''` (تُعبأ من `ts`) |
| `supplier_payments` | `reference` | `VARCHAR(80) NOT NULL DEFAULT ''` |
| `supplier_payments` | `status` | `VARCHAR(20) NOT NULL DEFAULT 'posted'` |
| `supplier_payments` | `idempotency_key` | `VARCHAR(120) NULL` |
| `supplier_payments` | `reversed_at` / `reversed_by` / `reversal_reason` | `NULL / NULL / ''` |

### 4.2 الفهارس

- `ix_purchase_invoices_due_date`
- `ix_supplier_payments_supplier_date (supplier_id, business_date)`
- `ix_supplier_payments_status`
- `ux_supplier_payments_idempotency` فريد جزئي حيث `idempotency_key IS NOT NULL`

### 4.3 ضمانات الترقية

- نسخة احتياطية موثّقة قبل الهجرة (`log_backup`) ثم DDL ورفع الإصدار في معاملة
  واحدة (`BEGIN IMMEDIATE`)؛ الفشل يترك المخطط السابق سليمًا.
- تعبئة `business_date` للسجلات القديمة من `substr(ts, 1, 10)` دون إعادة حساب أي
  مبلغ أو حذف أي صف.
- اختبارات: `test_schema_migration_v2_v3.py` (3) و`test_schema_migration_v1_v2.py`
  (محدّث لـv3)، واختبارات النسخ الاحتياطي/الاستعادة.

### 4.4 إثبات عدم لمس القاعدة الحقيقية

| القياس | القيمة |
|---|---|
| الملف | `.devdata\data\pharmadesk.db` |
| الحجم | `593,920` بايت |
| SHA-256 | `B4BE51D663051855AC0CC7DDCD308C544161408BA90A1373802A5CAD15EC135E` |
| عدد الجداول | 42 |
| النسخ الاحتياطية | 0 |
| المقارنة | مطابق تمامًا لما قبل بدء 6A (نفس البصمة) |

كل الاختبارات وشاشات الالتقاط عملت على مساحات مؤقتة تحت `.tmp` فقط.

---

## 5. محرك المستحقات — الخدمات والقواعد

### 5.1 واجهة `PurchasingService` (المستخدمة فعليًا)

- `create_supplier` / `update_supplier` / `list_suppliers`
- `create_purchase` / `update_draft` / `post_invoice` / `get_invoice` / `list_invoices`
- `create_return`
- `pay_supplier` / `reverse_payment` / `list_supplier_payments`
- `statement` / `statement_for_export` / `supplier_statement`
- `supplier_account` / `list_open_invoices` / `supplier_aging`
- `supplier_balance_equals_ledger`

### 5.2 قواعد الرفض المحمية (برسائل عربية)

- مبلغ سداد ≤ 0.
- طريقة دفع غير مدعومة.
- سداد نقدي بلا وردية مفتوحة.
- تخصيص أكبر من المتبقي على الفاتورة، أو أكبر من مبلغ الدفعة.
- تخصيص لنفس الفاتورة أكثر من مرة.
- تخصيص لفاتورة مورد آخر أو غير مرحّلة.
- مبلغ مرتجع يتجاوز الكمية المستلمة تراكميًا أو كمية التشغيلة.
- تعديل/عكس بلا صلاحية (يُفرض في الخدمة لا في الواجهة).
- مفتاح idempotency مكرر يعيد نفس الدفعة بدل إنشاء أخرى.

### 5.3 الأتمتة والحماية

- كل عملية مالية داخل `db.transaction()` واحدة.
- `write_audit` للأحداث الحساسة: `supplier.payment`, `supplier.payment.reverse`,
  `supplier.payment.credit`, `supplier.payment.purchase`, `purchase.return`.
- لا `float` في أي مبلغ؛ كل المقارنات عبر `Money` والطرحrounded إلى منزلتين.
- لا تعديل على حركة تاريخية؛ التصحيح بعكس موثّق.

---

## 6. الصلاحيات

| الصلاحية | ADMIN | PHARMACIST | ACCOUNTANT | STOREKEEPER | CASHIER |
|---|---|---|---|---|---|
| `purchases.post` (إنشاء/تعديل المورد) | ✓ | ✓ | — | ✓ | — |
| `purchases.return` | ✓ | ✓ | — | ✓ | — |
| `suppliers.payment.create` | ✓ | ✓ | ✓ | — | — |
| `suppliers.payment.reverse` | ✓ | — | — | — | — |
| `suppliers.statement.export` | ✓ | ✓ | ✓ | — | — |
| `purchases.read` (العرض) | ✓ | ✓ | ✓ | ✓ | — |

- السداد النقدي يتطلب أيضًا `cash.movement` + وردية مفتوحة؛ التحويل/البطاقة/
  الشيك/المحفظة لا تمس الخزينة.
- الواجهة تُخفي الأزرار غير المصرّح بها كتحسين بصري فقط؛ الحقيقة في الخدمة.
- اختبارات الصلاحيات: 5 أدوار في `test_payment_permissions_are_enforced_in_the_service`
  والسيناريو العملي (خطوات 1، 13، 16).

---

## 7. الواجهة وتجربة الاستخدام

### 7.1 صفحة الموردين

- **Master:** قائمة موردين (الاسم، المستحق، الحالة) بلا شريط تمرير أفقي؛ البحث
  بالاسم أو الهاتف؛ الصف المحدد يظل محفوظًا بعد التحديث.
- **Detail:** اسم المورد وحالته وبيانات التواصل والملاحظات، ثم 6 بطاقات ملخص
  (الرصيد، المشتريات، المدفوعات، المرتجعات، رصيد دائن، متأخر السداد)، ثم تبويبات:
  - الفواتير: 10 أعمدة مالية قابلة للفرز.
  - المدفوعات: المبلغ/المخصص/غير المخصص/الطريقة/المرجع/الحالة/المستخدم.
  - كشف الحساب: فلاتر على سطرين + ملخص + جدول رصيد متحرك + CSV/طباعة.
- **الحوارات:**
  - `SupplierDialog`: بيانات المورد والرصيد الافتتاحي والملاحظات.
  - `SupplierPaymentDialog`: مبلغ/طريقة/مرجع/ملاحظات + جدول الفواتير المفتوحة
    مع تخصيص يدوي و«اقتراح FIFO»، وتأكيد عند وجود جزء غير مخصص.
  - `StatementDialog`: فترة + نوع + تصدير.
  - `SupplierAgingDialog`: حتى تاريخ + جدول السلال + أساس الحساب.
- كل العمليات المالية تعرض تأكيدًا أو رسالة نجاح/خطأ عربية، ولا تُغلق الحوارات
  على خطأ.

### 7.2 شاشة المشتريات

- إضافة `due_date` و`paid_at_purchase` وطريقة/مرجع الدفع عند الإنشاء.
- عرض المتبقي وحالة السداد وحالة الإرجاع في القائمة والتفاصيل.
- لم تُكسر دورة الإنشاء/الترحيل/المرتجع الحالية.

### 7.3 RTL والجداول

- `LayoutDirection.RightToLeft` على مستوى التطبيق والنوافذ.
- الجداول قابلة للفرز عبر `SortableItem` بمفاتيح نصية/رقمية صحيحة (المال
  يُقارن كـ`Decimal` وليس كنص).
- الجداول العريضة (10 أعمدة) تتمرر أفقيًا عند 1366×768 بدل قص الأعمدة نهائيًا،
  وتظهر كاملة عند 1920×1080. أزرار/حقول الفلاتر لا تخرج عن حدود اللوحة.

### 7.4 لقطات الشاشة (دليل بصري)

`scripts/capture_phase6a_screens.py` يولّد 11 لقطة offscreen في
`.tmp/screenshots_6a/`:

- `suppliers_1366x768_{expanded,compact,hidden}.png`
- `suppliers_1536x864_{expanded,compact,hidden}.png`
- `suppliers_1920x1080_{expanded,compact,hidden}.png`
- `supplier_statement_1536x864_expanded.png`
- `supplier_payments_1536x864_expanded.png`

اللقطات كشفت خللين أُصلحا: بقاء لوحة كشف قديمة مرسومة فوق الجديدة، وضيق صف
فلاتر الكشف عند 1366. التفاصيل في §9.

---

## 8. Sidebar ثلاثي الحالات

| الحالة | العرض | المحتوى |
|---|---|---|
| Expanded | 250px | الشعار + العنوان + النص + الأيقونات + أسماء المستخدم |
| Compact | 68px | أيقونات فقط + Tooltips عربية لكل عنصر |
| Hidden | 0px | اختفاء الشريط مع بقاء زر الفتح/الإغلاق في الرأس |

- دورة الزر/`Ctrl+B`: `expanded → compact → hidden → expanded`.
- حفظ `ui.sidebar.mode` في الإعدادات، ويُقرأ عند إنشاء النافذة التالية.
- حركة 170ms `InOutCubic` على `minimumWidth`/`maximumWidth`، وليست `setFixedWidth`
  فورية.
- Tooltips عربية تتغير حسب الحالة، وزر الفتح يظل قابلًا للوصول في الحالة المخفية.
- المحتوى يستعيد المساحة كاملة في Hidden (اختبار: `stack.width` يزيد بمقدار
  عرض الشريط تقريبًا).
- لم تتأثر الاختصارات ولا التنقل ولا مسار الباركود (اختبار تنقل + `simulate_scan`
  مع الشريط المخفي).
- اختبارات المقاسات الثلاثة تتحقق من عدم تجاوز الصفحة للحدود وعدم قص المحتوى.

---

## 9. إصلاحات جودة اكتُشفت أثناء التنفيذ

### 9.1 `QTableWidget.selectRow()` لا تعمل تحت RTL في Qt 6.12

- **العَرَض:** تحديد المورد/الفاتورة برمجيًا لا يظهر، و`selected_id()` يعيد
  `None`، وبعض الحوارات تفتح بلا صف محدد.
- **السبب:** `selectRow`/`selectColumn` لا تعمل موثوقًا مع اتجاه RTL في هذا
  الإصدار.
- **الإصلاح:** مساعد `select_table_row(table, row)` يستخدم
  `setCurrentCell(row, 0)` + `setRangeSelected`، و`selected_id`/`selected_row`
  يرجعان للصف الحالي عند غياب `currentIndex`. استُبدلت كل الاستدعاءات في
  `pos.py`, `products.py`, `purchases.py`, `returns.py`, `stocktake.py`,
  `suppliers.py`, و`widgets.py`.
- **الأثر:** إصلاح سابق لكل الشاشات، وليس 6A فقط؛ الاختبارات الآن مستقرة.

### 9.2 بقاء لوحة كشف قديمة مرسومة فوق الجديدة

- `deleteLater()` وحدها تُبقي الويدجت القديم ظاهرًا حتى دورة الأحداث التالية،
  فتظهر بقعة مقصوصة أعلى جدول الكشف.
- الإصلاح: `_reset_statement_host()` يستدعي `hide()` + `setParent(None)` +
  `deleteLater()` قبل تركيب اللوحة الجديدة.

### 9.3 فلاتر الكشف تتجاوز لوحة 1366

- صف أفقي واحد بثمانية عناصر كان يتجاوز العرض ويُقص أول حقل.
- الإصلاح: `QGridLayout` على سطرين (الفترة في سطر، النوع/الأزرار في سطر)،
  واختبار اللقطة يؤكد عدم القص عند 1366 و1536.

### 9.4 تراكم قائمة الموردين أفقيًا

- عمود الهاتف في القائمة الرئيسية كان يضيّق عمود الاسم ويظهر شريط تمرير أفقي.
- الإصلاح: إسقاط عمود الهاتف من القائمة (الهاتف يظهر في بطاقة التفاصيل
  ويُبحث به) وتوسيع لوحة القائمة إلى 400px. لا فقدان بيانات.

### 9.5 اهتزاز اختبارات Sidebar

- انتظار ثابت 260ms كان غير موثوق تحت الحمل.
- الإصلاح: `qtbot.waitUntil(lambda: sidebar.width() == target)`.

---

## 10. الاختبارات والتحقق

### 10.1 الأوامر

```powershell
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m ruff check src tests
.venv\Scripts\python.exe -m ruff format --check src tests
.venv\Scripts\python.exe -m mypy src
```

### 10.2 النتيجة

| الفحص | النتيجة |
|---|---|
| `pytest -q` | **589 passed** (0 failed) |
| `ruff check src tests` | All checks passed |
| `ruff format --check src tests` | 136 files already formatted |
| `mypy src` | Success: no issues in 78 source files |

### 10.3 توزيع الاختبارات الجديدة/المحدّثة

| الملف | العدد | التغطية |
|---|---|---|
| `tests/integration/test_purchasing_payables.py` | 23 | سداد/تخصيص/عكس/مرتجع/كشف/أعمار/صلاحيات/تدقيق/idempotency |
| `tests/integration/test_suppliers_ui.py` | 16 | Master-Detail، الحوارات، الصلاحيات، Sidebar، المقاسات، التنقل والباركود |
| `tests/integration/test_pharmacy_operation_scenario.py` | 3 | سيناريو 24 خطوة + 5 أنماط باركود + wedge |
| `tests/integration/test_schema_migration_v2_v3.py` | 3 | ترقية/فشل/فهرس idempotency |
| `tests/integration/test_schema_migration_v1_v2.py` | محدّث | v1→v3 متسلسل |
| `tests/integration/test_backup.py` / `test_container.py` | محدّث | الإصدار 3 بدل 2 |
| `tests/integration/test_ui.py` | قائم | Dashboard/RTL بعد إصلاح التحديد |

### 10.4 ما تتحقق منه الاختبارات المالية

- مدفوع عند الشراء ينشئ دفعة + تخصيص + حركة خزينة (نقدي) ويحدّث الحالات.
- تخصيص جزئي/متعدد/فارغ، ورفض التجاوز/التكرار/فاتورة مورد آخر.
- الدفعة غير المخصصة ورصيد المورد الدائن.
- العكس: صلاحية المدير، إرجاع المتبقي، عكس الخزينة، بقاء الأثر بلا حذف.
- المرتجع يخفض المتبقي والمخزون ويحترم الحد التراكمي وتكلفة ما بعد الخصم.
- كشف الحساب: افتتاحي/متحرك/فلاتر/تصدير/صلاحية التصدير.
- أعمار الديون: السلال الخمس، `due_date` وإلا `invoice_date`، وأساس `mixed`.
- تطابق رصيد المورد مع الدفتر وتطابق رصيد العميل مع دفتره.
- سلامة سلسلة التدقيق (`audit.verify`) في نهاية اليوم.

---

## 11. القيود والمخاطر وخطة المراجعة

### 11.1 قيود معروفة (موثّقة صراحة)

1. **لا يوجد جهاز ماسح باركود فعلي** في بيئة التنفيذ. اختبار «الباركود» يمر عبر
   مسار POS الحقيقي (`BarcodeRouter` / `simulate_scan` / `parse_barcode`) ويحاكي
   Keyboard Wedge. يلزم اختبار جهاز واحد على الأقل (USB/Bluetooth) قبل الإنتاج.
2. **لا مصادر طبية موثوقة متاحة داخل البيئة.** كل الأدوية والتركيزات والباركودات
   في الاختبار **اصطناعية ومعلّمة**، ولا تُنسب لجرعات أو تحذيرات أو اعتماد دوائي.
3. **اللقطات offscreen** احتاجت تحميل خط Segoe UI من `C:\Windows\Fonts` للعرض
   الصحيح للنص العربي؛ هذا قيد بيئة الاختبار فقط. يلزم مرور بصري يدوي على شاشة
   حقيقية (خصوصًا 1366×768) قبل الإنتاج.
4. **جدول الفواتير (10 أعمدة)** يظهر شريط تمرير أفقي عند 1366×768. البيانات كلها
   متاحة ومرتبة، وتظهر الأعمدة كاملة عند 1920×1080. البديل (إخفاء أعمدة) لم
   يُختر لأنه يفقد معلومة مالية.
5. **الدفعة غير المخصصة** تخفض صافي رصيد المورد فورًا، ويظهر تفصيلها في سطر
   الدفعة. `credit_balance` لا يظهر إلا إذا تجاوز المسدد إجمالي الفواتير. هذا
   سلوك مقصود ومختبَر، ويحتاج اعتمادًا صريحًا ضمن OD-34 عند المراجعة.
6. **كشف الحساب** يبدأ برصيد افتتاحي صفر عند عدم تحديد `date_from`، وهو سلوك
   مقصود ومختبَر.
7. **الطباعة** تعتمد على `QtPrintSupport` وطابعة النظام؛ لم تُختبر طابعة حقيقية.
8. لا يوجد Git؛ كل التغييرات غير ملتزمة، والرجوع يعتمد على نسخ الملفات أو
   نسخة `.devdata` الاحتياطية عند الهجرة.

### 11.2 مخاطر منخفضة تحت المراقبة

- أعداد كبيرة من الفواتير/الدفعات: الاستعلامات مفهرسة، لكن `statement` يقرأ
  الدفتر بالكامل لنطاق الفترة. مقبول لصيدلية واحدة؛ يُقاس عند بيانات سنة كاملة.
- تغيير ترتيب أعمدة/حذف عمود في المستقبل قد يكسر اختبارات تعتمد على الفهارس
  الثابتة (مثل `item(0, 0)`).
- `SelectRow` البديل يعتمد على `setCurrentCell`؛ يجب استخدام `select_table_row`
  في أي جدول جديد، وعدم العودة إلى `selectRow`.

### 11.3 خطوات المراجعة المقترحة (قبل 6B)

1. مراجعة هذا التقرير وتقرير الاختبار العملي.
2. تشغيل الأوامر الأربعة أعلاه على جهاز نظيف.
3. فتح صفحة الموردين يدويًا على شاشة 1366×768 حقيقية وتجربة: مورد جديد →
   فاتورة → دفعة جزئية → عكس → كشف → تصدير.
4. تجربة ماسح فعلي واحد (EAN-13 على الأقل) على شاشة البيع.
5. اعتماد سلوك الرصيد الدائن (OD-34) كتابيًا.
6. عدم بدء Phase 6B قبل الإشارة الصريحة.

---

## 12. الملفات المتغيرة وخطوات التشغيل والتوقف

### 12.1 ملفات المصدر

| الملف | التغيير |
|---|---|
| `src/pharmadesk/application/permissions.py` | صلاحيات السداد/العكس/التصدير ومصفوفة الأدوار |
| `src/pharmadesk/application/dto.py` | حقول المورد/الفاتورة/الدفعة/الكشف/الأعمار |
| `src/pharmadesk/application/purchasing_service.py` | منطق الدفعات/التخصيص/العكس/الكشف/الأعمار/الحساب |
| `src/pharmadesk/application/settings_service.py` | `preference` / `set_preference` |
| `src/pharmadesk/infrastructure/persistence/models.py` | أعمدة/فهارس v3 |
| `src/pharmadesk/infrastructure/persistence/session.py` | `CURRENT_SCHEMA_VERSION = 3` و`ui.sidebar.mode` |
| `src/pharmadesk/infrastructure/persistence/migrations.py` | `_V3_DDL` + backup |
| `src/pharmadesk/ui/pages/suppliers.py` | الصفحة الجديدة والحوارات ولوحة الكشف |
| `src/pharmadesk/ui/pages/purchases.py` | الاستحقاق/المدفوع عند الشراء/الحالات |
| `src/pharmadesk/ui/main_window.py` | Sidebar ثلاثي + `Ctrl+B` + `simulate_scan` |
| `src/pharmadesk/ui/theme.py` | QSS Compact |
| `src/pharmadesk/ui/widgets.py` | `SortableItem`, `sort_keys`, `select_table_row`, fallbacks |
| `src/pharmadesk/ui/pages/{pos,products,purchases,returns,stocktake}.py` | استبدال `selectRow` بالمساعد الآمن |

### 12.2 الاختبارات والأدوات

- `tests/integration/test_purchasing_payables.py` (23)
- `tests/integration/test_suppliers_ui.py` (16)
- `tests/integration/test_pharmacy_operation_scenario.py` (3)
- `tests/integration/test_schema_migration_v2_v3.py` (3)
- تحديث `test_schema_migration_v1_v2.py`, `test_backup.py`, `test_container.py`
- `scripts/capture_phase6a_screens.py` (التقاط اللقطات)

### 12.3 الوثائق

- `docs/PHASE_6A_ANALYSIS.md` (تحليل سابق)
- `docs/PHASE_6A_REPORT.md` (هذا الملف)
- `docs/PHASE_6A_PRACTICAL_TEST_REPORT.md` (تقرير الاختبار العملي)

### 12.4 التشغيل

```powershell
# التطوير
.\scripts\dev.ps1 -m pytest -q
.\scripts\dev.ps1 -m ruff check .
.\scripts\dev.ps1 -m ruff format --check .
.\scripts\dev.ps1 -m mypy src

# لقطات 6A
.venv\Scripts\python.exe scripts\capture_phase6a_screens.py
```

### 12.5 الحالة النهائية

- **Phase 6A مكتملة ومختبرة.**
- **لم تبدأ Phase 6B.**
- بانتظار مراجعة المالك واعتماد القرارات الموثقة (خصوصًا OD-34 وسلوك الجدول
  العريض واختبار الماسح الفعلي).

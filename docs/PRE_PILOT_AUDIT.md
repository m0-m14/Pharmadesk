# التدقيق الفني قبل الـ Pilot — Pre-Pilot Audit

| البيان | القيمة |
|---|---|
| الملف | `docs/PRE_PILOT_AUDIT.md` |
| الإصدار | 1.1 |
| التاريخ | 2026-11-04 |
| النطاق | المخزون، الحسابات، الصلاحيات، سلامة البيانات، الساعة، التوثيق |
| الحالة | **Audit مكتمل + موانع Pre-Pilot مغلقة** — 15 ملاحظة مغلقة، 16 مفتوحة لا تحجب Pilot 0 المخبري |
| المرجع | `docs/ARCHITECTURE.md`، `docs/OPEN_DECISIONS.md`، `docs/PILOT_TEST_PLAN.md` |

> **قاعدة هذه الجولة:** لا حذف أو تعديل لبيانات تاريخية، ولا إصلاح تلقائي لأي
> اختلاف، ولا تغيير في سياسة محاسبية أو أرصدة دون قرار صاحب المشروع. الإصلاحات
> المنفذة موثقة في §8، وأي بند محاسبي غير محسوم (الضريبة) بقي مفتوحًا في
> `docs/OPEN_DECISIONS.md`.

---

## 1. الملخص التنفيذي

- تمت مراجعة طبقة التطبيق والـ Domain والـ Infrastructure والـ UI ذات الصلة.
- **لم يُعثر على مسار يبيع منتهيًا** بعد إصلاح D-10؛ الحظر مطبق في
  `post_sale` لكل أنواع البيع، والمرتجع/الإلغاء لا يعيدان المنتهي قابلًا للبيع.
- **FIN-01 مغلق:** استرداد المرتجع يوزّع خصم الفاتورة على البنود ولا يرد أكثر من المدفوع.
- **INV-A-01/INV-A-02 مغلقان ماليًا:** مرتجع الشراء تراكمي، وخصومات الشراء تخفض تكلفة
  الاقتناء وWAC. الضريبة مستبعدة مؤقتًا وتنتظر OD-39.
- **CLK-01 منفذ:** كشف رجوع الساعة والحظر والتصحيح الموثق، مع حد موثق للعبث المباشر.
- **SEC-01/SEC-06 مغلقان:** التكلفة محجوبة في الخدمة، وكل Use Case قراءة محمي.
- **SEC-02…SEC-05/SEC-07 مغلقة:** تدقيق الدخول، فرض تغيير كلمة المرور، هوية منفذ الاستعادة،
  Triggers وسلسلة التدقيق، وشاشة العرض.

### عدد الملاحظات

| الشدة | العدد | الحالة |
|---|---|---|
| حرج (Critical) | 1 | مغلق (FIN-01) |
| مرتفع (High) | 5 | مغلق (INV-A-01، INV-A-02 مع متابعة ضريبية OD-39، FIN-02، SEC-01، CLK-01) |
| متوسط (Medium) | 15 | 7 مغلق (FIN-05، SEC-02…SEC-06، DOC-05)، 8 مفتوح |
| منخفض (Low) | 9 | 1 مغلق (SEC-07)، 8 مفتوح |
| مُصلح سابقًا | 1 | CLK-03 |
| **الإجمالي** | **31** | **15 مغلق، 16 مفتوح** |

> الأعداد مبنية على المعرّفات المستقلة أدناه. بعض الملاحظات متقاطعة موضوعيًا (مثل
> WAC والتقارير) لكن لكل منها معرّف وشدة مستقلان.

---

## 2. المنهج وحدود التدقيق

### ما تم

1. قراءة مسارات البيع، المرتجع، الإلغاء، الشراء، الاستلام، مرتجع الشراء، التسوية،
   الحجر، الإعدام، التحصيل، الوردية، التقارير، النسخ الاحتياطي.
2. تتبع كل `apply_stock_delta` وكل كتابة `Sale`/`Payment`/`CustomerLedger`/
   `SupplierLedger`/`AuditLog`.
3. مراجعة الصلاحيات في `permissions.py` ومطابقتها مع الواجهة والخدمات.
4. مراجعة استخدام الوقت: `Clock`، `utc_now_iso`، `local_today_iso`،
   `datetime.now`.
5. مراجعة مخطط البيانات والقيود وعدم وجود Triggers.
6. تشغيل اختبارات الانحدار ذات الصلة، ثم المجموعة الكاملة.

### ما لم يتم

- لم تُجرَ تجربة ميدانية على جهاز صيدلية حقيقي.
- لم يُختبر قارئ أو طابعة فعليان.
- لم تُستورد بيانات صيدلية حقيقية مجهولة.
- لم يُختبر انقطاع الكهرباء فعليًا.
- لم يُعدَّل أي رصيد أو فاتورة أو سجل تاريخي.

---

## 3. تدقيق المخزون

### INV-A-01 — مرتجع الشراء لا يمنع تجاوز الكمية التراكمية — **High**

**الدليل:** `src/pharmadesk/application/purchasing_service.py:587-601`.

```python
if qty_base > item.qty_base:
    raise ValidationError("كمية المرتجع أكبر من كمية الشراء")
```

الفحص يقارن الكمية **المطلوبة في هذه العملية** بكمية البند الأصلية فقط، ولا يجمع
`PurchaseReturnItem.qty_base` السابقة لنفس `purchase_item_id`.

**الأثر:** إذا كان للبند 100 وحدة، أمكن إنشاء مرتجعين كل منهما 100 (أو أكثر) ما دام
الرصيد الفعلي في التشغيلة يسمح. النتيجة:

- رصيد المورد ينخفض أكثر من قيمة ما تم شراؤه.
- المخزون ينخفض مرتين لنفس الكمية.
- قد يصبح رصيد المورد سالبًا أو غير قابل للتسوية.

**ملاحظة:** فحص `batch.qty_on_hand_base` يمنع النزول تحت الصفر، لكنه لا يمنع تجاوز
كمية الفاتورة إذا كانت التشغيلة استقبلت كميات لاحقة.

**الحالة:** **مُغلق (2026-11-04)** — أُضيف فحص تراكمي داخل معاملة `create_return` بعد flush،
يجمع `PurchaseReturnItem.qty_base` السابقة مع الكميات المطلوبة في العملية الحالية (بما فيها البنود
المكررة) ويمنع تجاوز `item.qty_base` قبل أي كتابة مخزون. الاختبارات:
`tests/integration/test_inv_a01_purchase_returns.py` (4 ناجحة).

---

### INV-A-02 — WAC يتجاهل خصم البند وخصم الفاتورة والضريبة — **High**

**الدليل:** `purchasing_service.py:338-366` و`509-519`.

- `unit_cost_base = divide_money(line.unit_cost, factor)` (السعر قبل الخصم).
- `line_total = gross - line_discount` يُحسب للفاتورة، لكنه **لا** يدخل في WAC.
- `invoice.discount_total` و`invoice.tax_total` على مستوى الفاتورة ولا يوزَّعان على
  البنود.
- WAC يستخدم `item.unit_cost_base` مباشرة.

**الأثر:** تكلفة المخزون وCOGS والأرباح مبالغ فيها عند وجود خصم شراء، وربما عند
وجود ضريبة غير قابلة للخصم (سياسة الضريبة نفسها مفتوحة OD-03/OD-11).

**الحالة:** **مُغلق جزئيًا (2026-11-04)** — أصبح خصم البند وخصم الفاتورة يدخلان في تكلفة
الاقتناء: يُوزَّع خصم الفاتورة على البنود بنسبة صافي قيمة كل بند بطريقة أكبر البواقي، ثم تُحسب
`unit_cost_base = صافي قيمة البند / qty_base` ويُستخدم هذا الأساس في WAC ومرتجع الشراء. الضريبة
**مستبعدة** لأن النموذج لا يميز القابلة للاسترداد؛ تبقى معلقة في OD-39. الاختبارات:
`tests/integration/test_inv_a02_purchase_discounts.py` (8 ناجحة).

---

### INV-A-03 — WAC عند تسوية عجز جزئي: البسط والمقام غير متسقين — **Medium**

**الدليل:** `purchasing_service.py:512-519`.

```python
positive_received = item.qty_base - settled
new_qty = max(product.on_hand_base.amount, Decimal(0))
old_value = old_positive * product.cost_wac.amount
added_value = positive_received.amount * item.unit_cost_base.amount
product.cost_wac = Money.rounded((old_value + added_value) / new_qty, places=4)
```

عندما يوجد رصيد فعلي موجب **و**تشغيلة عجز سالبة في الوقت نفسه (ممكن إذا كان
الرصيد الموجب محجورًا/منتهيًا ثم بِيع بالسالب)، فإن:

- المقام `new_qty` يشمل كامل الكمية المستلمة.
- البسط `added_value` يشمل فقط الجزء غير المسدد من العجز.

النتيجة: WAC أقل من القيمة الحقيقية، وتقييم المخزون غير متسق. السيناريو نادر لكنه
ممكن، والنتيجة المالية غير قابلة للتفسير.

**الحالة:** مفتوح — يحتاج قرار محاسب (OD-30).

---

### INV-A-04 — مرتجع الشراء لا يعيد حساب WAC — **Medium**

**الدليل:** `purchasing_service.py:605-617` — `apply_stock_delta` ينقص الكمية فقط،
ولا يُعاد حساب `product.cost_wac` بعد المرتجع.

**الأثر:** إذا أُرجع صنف بتكلفة أعلى/أقل من المتوسط، يبقى WAC للرصيد المتبقي كما هو،
فتُحسب COGS للمبيعات التالية بتكلفة غير ممثلة للرصيد. لا توجد حركة قيمة أو تسوية
WAC.

**الحالة:** مفتوح — OD-21/OD-30.

---

### INV-A-05 — التسوية الموجبة لا تعيد تقييم المخزون — **Medium**

**الدليل:** `inventory_service.py:120-176`.

`adjust` يقبل `qty_delta` فقط، بلا تكلفة، ويستدعي `apply_stock_delta` ثم ينتهي. لا
يُعاد حساب `cost_wac` ولا يُنشأ أي أثر قيمة.

**الأثر:** إضافة كمية (جرد/افتتاحي/تصحيح) تزيد قيمة المخزون بقيمة WAC القديمة
تلقائيًا، بلا مستند قيمة. هذا قد يكون مقبولًا كسياسة «الكمية تُقيَّم بالمتوسط»، لكنه
يجب أن يكون قرارًا صريحًا لا سلوكًا ضمنيًا. كذلك لا يمكن تسجيل تكلفة مختلفة
للتسوية.

**الحالة:** مفتوح — OD-21/OD-30.

---

### INV-A-06 — ازدواج دالة تقييم المخزون — **Low**

**الدليل:** `inventory_service.py:342-347` و`report_service.py:449-454` — نفس
المعادلة `Product.on_hand_base * Product.cost_wac` في مكانين.

**الأثر:** خطر انحراف مستقبلي إذا تغيرت سياسة التقييم في أحدهما. حاليًا النتيجتان
متطابقتان. التقييم يشمل المنتهي/المحجور عمدًا (INV-16)، لكن لا توجد دالة «قيمة
قابلة للبيع» إجمالية منفصلة.

**الحالة:** ملاحظة صيانة — لا تتطلب قرار مالك.

---

### INV-A-07 — فحص الاتساق لا يغطي التكلفة ولا الحالات — **Low**

**الدليل:** `inventory_service.py:301-340`.

الفحص يتحقق من:

- `product.on_hand_base == sum(batch.qty_on_hand_base)`
- `== sum(stock_movements.qty_delta_base)`
- عدم وجود تشغيلة سالبة بغير `shortage`

ولا يتحقق من: صحة `cost_wac`، اتساق `SaleItem.cost_total`، حالات `Batch.status`
المسموحة، أو `customer.balance`/`supplier.balance` مقابل الدفتر (توجد دوال منفصلة
`balance_equals_ledger`).

**الحالة:** تحسين مقترح — لا يحجب Pilot.

---

### INV-A-08 — تاريخ عمل الاستيراد يعتمد UTC لا `Clock` — **Low**

**الدليل:** `import_service.py:829` — `business_date=utc_now_iso()[:10]`.

في مصر (UTC+2) أي استيراد بين منتصف الليل والثانية صباحًا يُسجَّل باليوم السابق.
الكميات صحيحة، لكن التاريخ المحاسبي والاختبارات قد يختلفان.

**الحالة:** مرتبط بتصميم الساعة وتوحيد `Clock` (CLK-02).

---

### INV-A-09 — المرتجع بلا مفتاح Idempotency — **Low**

**الدليل:** `sales_service.py:789-829` — كل استدعاء ينشئ `SaleReturn` جديدًا
برقم مستند جديد. الحد الأعلى هو الكمية المتبقية، لذا لا يمكن تجاوز الكمية، لكن
نقرتين متتاليتين قد تنشئان مرتجعين مشروعين بكميتين مختلفتين إذا بقيت كمية.

**الحالة:** ملاحظة — لا تحجب Pilot؛ الواجهة تعطل الزر أثناء العملية.

---

### ما تم التحقق من صحته في المخزون

- **FEFO لا يختار منتهيًا**: `stock_queries.sellable_condition` + اختبارات
  `test_fefo_skips_expired_batch…` و`test_fefo_never_allocates…`.
- **Sellable منفصل عن Physical**: `Product.on_hand_base`/`Batch.qty_on_hand_base`
  فعليان، و`stock_report` يعرض `sellable_on_hand`/`sellable_value` منفصلين.
- **المرتجع الافتراضي حجر**: `sales_service.py:897-908`، واختبارات
  `test_default_return_quarantines…`.
- **restock يحتاج صلاحية + مرجع فحص**: `sales_service.py:909-923`.
- **الاستلام/التسوية الموجبة على تشغيلة غير صالحة مرفوض**: `purchasing_service.py:442-456`
  و`inventory_service.py:138-148`.
- **الحجر/الإعدام ذريان**: معاملة واحدة، واختبار
  `test_quarantine_and_writeoff_failures_roll_back_every_balance`.
- **لا ازدواج خصم عند البيع**: كل تخصيص FEFO ينشئ حركة واحدة، واختبار
  `test_multi_batch_sale_consumes_batches_in_fefo_order`.

---

## 4. تدقيق الحسابات

### FIN-01 — استرداد المرتجع لا يوزّع خصم الفاتورة — **Critical**

**الدليل:**

- خصم الفاتورة يُخزَّن منفصلًا عن البنود: `sales_service.py:394`،
  `Sale.invoice_discount`، و`SaleItem.line_total` لا يتضمنه.
- حساب المرتجع: `sales_service.py:870-872`.

```python
net_unit = divide_money(item.line_total, item.qty_units.amount, places=4)
returned_units = divide_quantity(qty_base, item.factor.amount)
refund = Money.rounded(net_unit.amount * returned_units.amount, places=2)
```

- الاسترداد النقدي: `sales_service.py:981-989` — `cash_refund = returned_total -
  receivable_reduction`.

**السيناريو العددي:**

| البند | القيمة |
|---|---|
| سعر البند | 100.00 |
| خصم فاتورة | 10.00 |
| الإجمالي المدفوع | 90.00 |
| مرتجع كامل | — |
| الاسترداد الحالي | **100.00** |
| الزيادة | **10.00** |

**الأثر:** خسارة نقدية مباشرة لكل مرتجع على فاتورة بها خصم إجمالي. يظهر أيضًا
في فاتورة آجلة مدفوعة جزئيًا: قد يرد نقدًا أكثر مما دُفع.

**لماذا لم يُصلح الآن؟** لأنه يغيّر مبلغ الاسترداد وسياسة توزيع الخصم على البنود،
وهو قرار مالي (OD-33). الإصلاح المقترح لاحقًا: توزيع `invoice_discount` نسبيًا على
البنود عند البيع أو عند المرتجع، بحيث يكون مجموع `refund` لكل بند = الجزء المدفوع
فعليًا منه.

**الحالة:** **مُغلق (2026-11-04)** — يُوزَّع `invoice_discount` على البنود بنسبة قيمتها قبل
الخصم بطريقة أكبر البواقي، ويُحسب الاسترداد من صافي البند بعد نصيبه، مع سقف
`paid_total - مجموع المدفوعات الخارجة`، وتخفيض المديونية أولًا للفاتورة غير المدفوعة، ومنع تكرار
الاسترداد، وحفظ تفاصيل التوزيع في Audit. الاختبارات:
`tests/integration/test_fin01_returns.py` (10) و`tests/unit/test_pricing_allocation.py` (8).

---

### FIN-02 — تقارير الأرباح تتجاهل خصم الفاتورة والمرتجعات — **High**

**الدليل:** `report_service.py:199-210` و`226-248`.

- `revenue` = `SUM(SaleItem.line_total)` — لا يخصم `Sale.invoice_discount`.
- `cost` = `SUM(SaleItem.cost_total)` — لا يعكس COGS للمرتجع.
- `profit = revenue - cost`.
- بينما `SalesReportRow.total` يستخدم `Sale.total` بعد خصم الفاتورة.

**الأثر:**

1. الربح مبالغ فيه بمقدار خصم الفاتورة.
2. المرتجعات لا تخفض الإيراد ولا COGS في التقرير، فيظهر ربح لم يتحقق.
3. `test_historical_reports_survive_collection_and_return` يثبّت بقاء **إجمالي
   المبيعات** تاريخيًا (سياسة مقصودة)، لكنه لا يبرر تجاهل الخصم في **الربح**.

**الحالة:** **مُغلق (2026-11-04)** — `financial_summary` يفصل إجمالي المبيعات وخصم البنود وخصم
الفاتورة وصافي المبيعات وCOGS ومرتجعات المبيعات وقيمتها الدفترية ومجمل/صافي الربح والمصروفات،
ويُعرض في تبويب «الملخص المالي». الاختبارات:
`tests/integration/test_fin02_financial_reports.py` (8).

---

### FIN-03 — `credit_total` لا يعكس المرتجعات أو التحصيلات — **Medium**

**الدليل:** `report_service.py:67-74` و`cash_service.py:224-228` — الفلتر
`CustomerLedger.entry_type == "sale"` فقط.

**الأثر:**

- بطاقة «آجل اليوم» تعرض إجمالي الآجل الجديد، لا صافي الآجل بعد مرتجع نفس اليوم.
- ملخص الوردية يعرض `credit_total` بلا خصم التحصيلات أو المرتجعات.
- «مديونية العملاء» (`Customer.balance`) منفصلة وصحيحة، لذا الالتباس في التسمية
  والرقم وليس في الرصيد نفسه.

**الحالة:** مفتوح — توضيح سياسة العرض (OD-35). ليس Bug أرصدة.

---

### FIN-04 — سداد المورد قد يترك جزءًا غير مخصص بصمت — **Medium**

**الدليل:** `purchasing_service.py:694-716`.

```python
remaining = amount
for invoice in open_invoices:
    ...
if remaining > Money.zero():
    # لا يوجد فحص هنا
supplier.balance = supplier.balance - amount
```

إذا كان `supplier.balance` أكبر من مجموع `due` للفواتير المفتوحة (مثل رصيد افتتاحي
أو مرتجع سابق)، يُسجَّل السداد كاملًا وينخفض رصيد المورد، لكن جزءًا منه لا يُخصَّص
لفاتورة. لا خطأ، لكن التتبع المالي ناقص.

**الحالة:** مفتوح — OD-29/OD-34 (سياسة الدفع الزائد وسداد المورد).

---

### FIN-05 — تقارير المرتجعات غير موجودة ككيان مالي — **Medium**

**الدليل:** `SaleReturn` و`SaleReturnItem` يُكتبان في `sales_service.py:830-956`،
لكن `report_service` لا يستعلم عنهما إطلاقًا.

**الأثر:** لا يوجد تقرير «مرتجعات اليوم»، ولا صافي مبيعات، ولا عكس COGS. يمكن
الاعتماد على `customer_ledger` للرصيد، لكن ليس على تقارير الربح.

**الحالة:** **مُغلق (2026-11-04)** — أُضيفت تقارير مستقلة للمرتجعات النقدية والآجلة والتحصيلات
وعكس تكلفة المرتجع وفق `SaleItemBatch.unit_cost_base` المسجل وقت البيع لا WAC الحالي.

---

### FIN-06 — سنة أرقام المستندات من ساعة النظام — **Low**

**الدليل:** `session.py:277-289` — `datetime.now().astimezone().strftime("%Y")`.

**الأثر:** إذا كانت الساعة خاطئة أو تغيّرت عند رأس السنة، قد يحمل المستند سنة
مختلفة عن `business_date`. لا يؤثر على الأرصدة، لكنه يؤثر على الترقيم والتقارير.

**الحالة:** مرتبط بتصميم الساعة (CLK-02).

---

### FIN-07 — نموذج الضريبة غير محسوم — **Low**

الضريبة تُمرَّر من المستدعي (`pricing.py`) وقيمتها الافتراضية صفر. WAC يعتمد تكلفة
قبل الضريبة. هذا متسق مع OD-03/OD-11 المفتوحين، وليس Bug.

---

### ما تم التحقق من صحته ماليًا

- **الآجل لا يدخل النقدية**: `post_sale` يسجّل `CashMovement` فقط للمدفوع، و
  `expected_cash` يجمع الحركات النقدية. اختبار
  `test_credit_sale_partial_and_repeated_collections`.
- **التحصيل لا يُضاعف**: `collect_payment` ينشئ `CustomerPayment` واحدًا ويخصم
  الرصيد مرة واحدة، مع تخصيص للفواتير.
- **الإلغاء يعيد النقدية والمخزون**: `void_sale` ينشئ حركة `out` ويعيد الكمية،
  واختبار `test_void_restores_stock_and_cash…`.
- **فشل بيع متعدد البنود يلغي كل شيء**: اختبار
  `test_failed_multi_line_sale_rolls_back_all_stock_changes`.
- **إعادة إرسال نفس السلة لا تُنشئ بيعًا ثانيًا**: `cart.uid` + فحص
  `Sale.uid`، واختبار `test_retry_same_cart_is_idempotent`.
- **إغلاق الوردية يوازن النقدية**: اختبار `test_expense_and_close_match_real_cash`.
- **الدقة العشرية**: `Money` و`Quantity` بأعداد صحيحة، واختبارات
  `tests/unit/test_money.py` و`test_quantity.py` و`test_value_object_types.py`.
- **النسخ الاحتياطي والاستعادة**: manifest + SHA-256 + `integrity_check`،
  واختبارات `test_backup*.py` و`test_backup_restore_preserves_movements_and_audit_chain`.

---

## 5. تدقيق الصلاحيات والأمن

### SEC-01 — تسريب التكلفة لأدوار لا تملك `REPORTS_COST` — **High**

**الدليل:**

- `catalog_service.py:129-169` — `get_product` بلا `actor` ويعيد `cost_wac`.
- `ui/pages/products.py:466-467` — يعرض «التكلفة (متوسط)» لكل من يفتح الشاشة.
- شاشة الأصناف متاحة للجميع: `main_window.py:197-202` (`lambda _a: True`).
- `inventory_service.py:59-118` — `list_batches` بلا `actor` ويعيد `unit_cost`.
- `inventory_service.py:241-278` — `movements` بلا `actor` ويعيد `unit_cost`.
- `inventory_service.py:342-347` — `total_stock_value` بلا `actor`.
- `ui/pages/inventory.py:221,257,268` — يعرض عمود «التكلفة» وقيمة المخزون.
- شاشة المخزون متاحة لمن يملك `REPORTS_VIEW`، والكاشير يملكها:
  `main_window.py:222-227` و`permissions.py:120-130`.

**الأثر:** الكاشير/أمين المخزن يرى تكلفة الشراء ومتوسط التكلفة وقيمة المخزون،
مخالفًا `REPORTS_COST` (وهي غير ممنوحة لهما: `permissions.py:120-145`). هذا يخالف
مبدأ «الخدمة هي حد الأمان» وليس إخفاء الأزرار.

**الحالة:** **مُغلق (2026-11-04)** — التكلفة تُحجب في Application Service عبر `REPORTS_COST`،
لا بإخفاء UI. قراءات الأصناف/المخزون/التقارير/البحث/التفاصيل تمرر `actor` إلزاميًا، وقراءات فواتير
الشراء والموردين تتطلب `PURCHASES_POST` أو `PURCHASES_RETURN` أو `REPORTS_COST`. الاختبارات:
`tests/integration/test_sec01_cost_visibility.py` (3) و`test_sec02_sec06_security.py` (12).

**أثر على Pilot:** قد يفشل PILOT-09 إذا تحقق المختبر من ظهور التكلفة.

---

### SEC-02 — لا تدقيق لنجاح/فشل تسجيل الدخول — **Medium**

**الدليل:** `auth_service.py:105-162` — لا `write_audit` داخل `authenticate`، لا
للنجاح ولا للفشل ولا للقفل.

**الأثر:** لا يمكن تتبع محاولات الدخول الفاشلة أو معرفة من دخل ومتى من سجل
التدقيق (يوجد `last_login_at` فقط على المستخدم). القفل بعد 5 محاولات يعمل، لكنه
غير مسجل.

**الحالة:** **مُغلق (2026-11-04)** — `authenticate` يسجل `auth.login_success` و`auth.login_failed`
و`auth.login_blocked` و`auth.account_locked` عبر `write_audit`، مع سبب للمحاولة المرفوضة.

---

### SEC-03 — `must_change_password` لا يُفرض — **Medium**

**الدليل:** `auth_service.py:205` و`255` تضبطان العلم، لكن لا يوجد أي قراءة له في
`authenticate` أو `ui/login.py:112-116`.

**الأثر:** المستخدم الجديد الذي أنشأه المدير بكلمة مرور معروفة يمكنه الاستمرار بها
بلا تغيير. هذا يخالف نية الحقل.

**الحالة:** **مُغلق (2026-11-04)** — `Actor.must_change_password` مفروض داخل `require()` قبل فحص
الصلاحية، فترفض كل عملية محمية بكلمة مرور مؤقتة، ويُستثنى `change_own_password` فقط. الواجهة تمنع
فتح التطبيق قبل التغيير وتحدّث `container.actor` بعد النجاح.

---

### SEC-04 — استعادة النسخة تُسجَّل بـ`actor=None` — **Medium**

**الدليل:** `backup_service.py:278-287` — `write_audit(actor=None, action="backup.restore")`.

**الأثر:** أخطر عملية (استبدال قاعدة البيانات) لا تُنسب إلى منفذها. كذلك
`restore_backup` يستدعي `create_backup` الذي يتطلب `ADMIN_BACKUP`، فإن مُنح دور
مخصص `ADMIN_RESTORE` فقط سيفشل (`backup_service.py:82,238`).

**الحالة:** **مُغلق (2026-11-04)** — الاستعادة تتطلب `ADMIN_RESTORE` وحده وتنشئ نسخة ما قبل
الاستعادة داخليًا، ويُسجَّل Audit الاستعادة باسم المنفذ ودوره و`user_id` والنسخة التلقائية، ويُربط
actor إن وُجد المستخدم في القاعدة المستعادة.

---

### SEC-05 — سلسلة التدقيق غير محمية على مستوى القاعدة ولا تُتحقق في التشغيل — **Medium**

**الدليل:**

- `audit.py:25-64` — السلسلة تُبنى بالقراءة ثم الكتابة.
- `audit.py:67-85` — `verify_audit_chain` موجودة لكنها لا تُستدعى من كود الإنتاج؛
  فقط من اختبارات `test_expiry_lifecycle_closure.py`.
- لا توجد `CREATE TRIGGER` تمنع `UPDATE`/`DELETE` على `audit_log` (تم البحث في
  `src` و`tests`، لا نتائج).
- `ADMIN_AUDIT` موجودة (`permissions.py:43`) لكن لا توجد شاشة لها في
  `main_window.py:187-265`.

**الأثر:** أي وصول مباشر لملف SQLite يمكنه تعديل أو حذف سجل، وإعادة حساب السلسلة
أو حذفها. التطبيق نفسه لا يتحقق من السلسلة عند البدء، فلا يكتشف التعديل.

**ملاحظة تزامن:** SQLite WAL يمنع عمليتي كتابة متزامنتين؛ لذا «تفرع» السلسلة تحت
التزامن ضعيف الاحتمال، لكنه غير مضمون بقيد قاعدة بيانات. الأهم هو غياب المنع
المباشر والتحقق الدوري.

**الحالة:** **مُغلق مع حد موثق (2026-11-04)** — Triggers `audit_log_no_update`/
`audit_log_no_delete` تُنشأ في `create_schema` وتُعاد في `verify_schema`، وتُتحقق سلسلة التجزئة عند
`AppContainer.for_database` وتُعرض في شاشة «سجل التدقيق» مع تحذير في شريط الحالة. الحد: الوصول
المباشر لملف SQLite يمكنه إسقاط Trigger، لكن كسر السلسلة يبقى مكتشفًا عند البدء.

---

### SEC-06 — دوال قراءة كثيرة بلا `require` — **Medium**

**الدليل:** أمثلة مؤكدة:

| الدالة | الملف/السطر |
|---|---|
| `catalog.get_product` | `catalog_service.py:129` |
| `catalog.search_products` | `catalog_service.py:60` |
| `inventory.list_batches` | `inventory_service.py:59` |
| `inventory.movements` | `inventory_service.py:241` |
| `inventory.total_stock_value` | `inventory_service.py:342` |
| `sales.list_sales` | `sales_service.py:165` |
| `sales.get_sale` | `sales_service.py:213` |
| `customer.statement` | `customer_service.py:174` |
| `customer.list_customers` | `customer_service.py:46` |
| `purchasing.list_invoices` | `purchasing_service.py:190` |
| `purchasing.get_invoice` | `purchasing_service.py:233` |
| `cash.list_movements` | `cash_service.py:328` |
| `cash.list_expenses` | `cash_service.py:354` |
| `backup.list_backups` | `backup_service.py:177` |
| `backup.verify_backup` | `backup_service.py:216` |
| `reports.dashboard` | `report_service.py:46` |
| `reports.total_stock_value` | `report_service.py:449` |
| `settings.all/get` | `settings_service.py:22-29` |

**الأثر:** الواجهة تخفي الصفحات، لكن أي استدعاء مباشر للخدمة (أو مسار UI جديد)
يتجاوز الصلاحية. هذا يخالف تعليق `permissions.py:1-5` («Authorization is enforced
in the service layer»).

**الحالة:** **مُغلق (2026-11-04)** — كل الدوال المذكورة (وغيرها) صارت تتطلب `actor` وتستدعي
`require`/`require_any` بصلاحية القراءة المناسبة. لم يبق مسار `actor=None` في Catalog/Inventory/
Sales. الاختبارات: `tests/integration/test_sec02_sec06_security.py` (12).

---

### SEC-07 — لا شاشة لعرض سجل التدقيق — **Low**

`ADMIN_AUDIT` موجودة لكنها غير مستخدمة في أي صفحة. المدقق لا يستطيع رؤية السلسلة
من التطبيق. مرتبط بـSEC-05.

**الحالة:** **مُغلق (2026-11-04)** — صفحة «سجل التدقيق» مرتبطة بـ`ADMIN_AUDIT` وتعرض السلسلة
ونتيجة التحقق، مع تحذير عام في شريط الحالة عند كسرها.

---

### ما تم التحقق من صحته أمنيًا

- **كل Use Case كاتب تقريبًا يستدعي `require`**: البيع، الإلغاء، المرتجع، الشراء،
  مرتجع الشراء، السداد، التحصيل، الإعدام، الحجر، التسوية، الوردية، المصروف،
  الاستيراد، النسخ الاحتياطي، المستخدمين، الإعدادات.
- **حظر المنتهي لا يُتجاوز بأي صلاحية**: اختبارات
  `test_all_permissions_and_override_reasons_cannot_sell_expired` و
  `test_admin_permissions_cannot_override_expiry` و
  `test_negative_stock_override_cannot_bypass_expiry`.
- **الصلاحية في الخدمة لا في الزر**: اختبار
  `test_unauthorized_void_and_inventory_adjust_are_rejected`.
- **الواجهة تخفي الصفحات غير المصرح بها**: اختبار `test_cashier_sees_only_permitted_pages`.
- **النسخ الاحتياطي يرفض التلاعب**: اختبارات `test_backup.py` و`test_backup_deep.py`.

---

## 6. سلامة الساعة

### CLK-01 — لا توجد حماية من رجوع ساعة النظام — **High**

**الدليل:** `domain/clock.py:28-36` — `SystemClock` يقرأ ساعة النظام مباشرة. لا
HWM، لا Monotonic، لا كشف منطقة زمنية، ولا حالة `clock.suspect`.

**الأثر:** رجوع يوم واحد يعيد تشغيلة منتهية إلى «صالحة» في نظر `Clock.today()`.
هذا هو الخطر الوحيد المتبقي على قاعدة D-10.

**الحالة:** **مُغلق (2026-11-04)** — نُفذ `ClockGuard` مع HWM وMonotonic وفحص `utcoffset`،
وحالات `ok`/`suspect`/`blocked`، وحظر العمليات الحساسة عند الشك بلا صلاحية تجاوز، وتصحيح موثق
بسبب ومصدر تحقق يحجر التشغيلات المتنازع عليها. الاختبارات:
`tests/unit/test_clock_guard.py` (3) و`tests/integration/test_clk01_clock_integrity.py` (4).
يبقى اعتماد العتبات ميدانيًا، والحماية كشفية لا تمنع مديرًا بعبث مباشر في ملف SQLite.

---

### CLK-02 — الساعة المحقونة لا تغطي كل الكتابات الزمنية — **Medium**

**الدليل:**

- `Clock` يُستخدم في الصلاحية والوردية والتقارير.
- لكن `utc_now_iso()` و`local_today_iso()` تقرأ النظام مباشرة:
  `session.py:60-65`.
- التدقيق يستخدم `utc_now_iso()` لا `Clock`: `audit.py:38`.
- الدخول يستخدم `datetime.now(UTC)`: `auth_service.py:111`.
- أسماء النسخ تستخدم `datetime.now(UTC)`: `backup_service.py:84`.
- تسلسل المستندات يستخدم سنة النظام: `session.py:281`.
- الاستيراد يستخدم `utc_now_iso()[:10]`: `import_service.py:829`.

**الأثر:** حتى لو حُسمت الصلاحية، تبقى التواريخ المالية والتدقيق قابلة للتأثر
بتغيير الساعة، وقد تختلف عن `business_date`. التصميم المقترح يجب أن يوحّدها.

**الحالة:** **مُغلق (2026-11-12)** — أصبح لكل وحدة عمل ساعة محقونة واحدة
(`clock_scope` في `session.py`) يشتق منها `utc_now_iso()` و`local_today_iso()`
وسنة تسلسل المستندات وتوقيت التدقيق والحركات وأسماء النسخ الاحتياطية وتاريخ
حركة الاستيراد وتوقيت الدخول وقفل الحساب وتاريخ العمل الافتراضي في الواجهة.
الاختبارات: `tests/integration/test_clk02_time_source.py` (5) و
`tests/unit/test_clock_time_source.py` (5)، إضافة إلى إصلاح
`test_path_isolation.py::test_no_database_file_was_created`. لم يتغير المخطط
ولا أي سياسة محاسبية. يتبقى أن مولّد ULID (`ids.py`) يستخدم زمن النظام عمدًا
لضمان تفرد المعرّفات، وهو معرّف لا تاريخ مالي.

---

### CLK-03 — Bug الإلغاء يستخدم تاريخ الوردية (مُصلح) — **Fixed**

**الدليل قبل الإصلاح:** `sales_service.py` كان:

```python
business_day = date.fromisoformat(shift.business_date)
...
if _is_unsafe_batch(batch, business_day):
    batch.status = "quarantined"
```

**السيناريو:** وردية بدأت 2031-03-15، تشغيلة تنتهي 2031-03-16، بيع في 15، ثم
تقدم الوقت إلى 17 والوردية ما زالت مفتوحة، ثم إلغاء الفاتورة. الفحص بتاريخ الوردية
(15) يرى التشغيلة صالحة، فلا يحجرها، فتعود قابلة للبيع وهي منتهية.

**الإصلاح:** `sales_service.py:698-702` — استخدام `self._clock.today()` لقرار
الصلاحية، مع إبقاء `shift.business_date` لتاريخ الحركة المحاسبي.

**الدليل:** الاختبار الجديد
`tests/integration/test_expiry_lifecycle_closure.py::test_void_quarantines_batch_that_expired_during_an_open_shift`.
تم التحقق من أنه **يفشل** قبل الإصلاح (`active` بدل `quarantined`) و**ينجح** بعده.

---

## 7. التوثيق والاتساق

### DOC-01 — تكرار أرقام INV-15…INV-18 — **Medium**

**الدليل:** `docs/ARCHITECTURE.md:462-475` يعرّف INV-15…18 للصلاحية/المخزون، ثم
يعيد استخدام نفس الأرقام لبنود المستندات/الآجل في السطور 466-475. هذا يجعل
الإحالات غامضة (مثل «INV-18» تشير إلى شيئين).

**الحالة:** إصلاح توثيقي فقط — يحتاج إعادة ترقيم متسقة.

---

### DOC-02 — INV-20 يعد بحركة `cost_variance` غير موجودة — **Medium**

**الدليل:** `docs/ARCHITECTURE.md:480-482` يقول إن فرق تكلفة تسوية العجز يُسجَّل
`cost_variance`. البحث في `src` لا يجد أي `cost_variance`. الكود يكتب حركة
`shortage_settlement` مع نص تفسيري في `reason` فقط
(`purchasing_service.py:470-496`).

**الأثر:** وثيقة معمارية تعِد بأثر محاسبي غير منفذ؛ قد يبني المحاسب توقعات خاطئة.
هذا مرتبط مباشرة بـOD-30.

**الحالة:** مفتوح — إما تنفيذ `cost_variance` بعد قرار OD-30، أو تعديل الوثيقة
لتوضح أنه تحليل/مستقبلي.

---

### DOC-03 — ملفان بالرقم ADR-0009 — **Low**

`docs/ADR/0009-expiry-lifecycle-and-destruction-analysis.md` و
`docs/ADR/0009-schema-migrations-policy.md`. يلزم إعادة ترقيم أحدهما.

---

### DOC-04 — اختبارات الشراء تستخدم تاريخ اليوم الحقيقي مع `FixedClock` — **Low**

**الدليل:** `tests/support.py:72-76` — `invoice_date=local_today_iso()` بينما
الاختبارات تستخدم `FixedClock`. لا يغيّر الكميات، لكنه قد يجعل تاريخ الفاتورة
مختلفًا عن `Clock.today()` ويصعّب اختبارات التاريخ.

**الحالة:** تحسين اختبارات.

---

### DOC-05 — `OPEN_DECISIONS.md` لا يعكس كل الأسئلة الجديدة — **Medium**

**الحالة:** **مُغلق (2026-11-04)** — حُدّث إلى الإصدار 2.5: أُغلقت OD-33/35/36/37،
وأُضيف OD-39 للضريبة، وحُدثت حالة OD-32/34.

---

## 8. الإصلاحات المنفذة في هذه الجولة

| البند | التغيير | الاختبار |
|---|---|---|
| CLK-03 (سابق) | `_void_in_session` يستخدم `Clock.today()` | `test_void_quarantines_batch_that_expired_during_an_open_shift` |
| FIN-01 | توزيع خصم الفاتورة على البنود وحساب الاسترداد من الصافي مع سقف المدفوع | `test_fin01_returns.py` (10)، `test_pricing_allocation.py` (8) |
| SEC-01 | حجب التكلفة في الخدمة عبر `REPORTS_COST` | `test_sec01_cost_visibility.py` (3) |
| INV-A-01 | حد تراكمي لمرتجع الشراء داخل المعاملة | `test_inv_a01_purchase_returns.py` (4) |
| CLK-01 | `ClockGuard` + HWM/Monotonic/حالات/تصحيح موثق | `test_clock_guard.py` (3)، `test_clk01_clock_integrity.py` (4) |
| FIN-02/FIN-05 | تقارير تفصل الإجمالي/الخصومات/الصافي/COGS/المرتجعات | `test_fin02_financial_reports.py` (8) |
| SEC-02 | تدقيق الدخول الناجح/الفاشل/المقفل | `test_sec02_sec06_security.py` (12) |
| SEC-03 | فرض `must_change_password` | `test_sec02_sec06_security.py` |
| SEC-04 | استعادة بهوية المنفذ ونسخة تلقائية | `test_sec02_sec06_security.py` |
| SEC-05 | Triggers وسلسلة تُتحقق عند البدء وتُعرض | `test_sec02_sec06_security.py` |
| SEC-06 | حراسة كل Use Case قراءة | `test_sec02_sec06_security.py` |
| SEC-07 | شاشة «سجل التدقيق» | `test_ui.py` |
| INV-A-02 | خصومات الشراء تخفض تكلفة الاقتناء وWAC؛ الضريبة مستبعدة | `test_inv_a02_purchase_discounts.py` (8) |

**ما لم يتغير:** لا تعديل على معاملات تاريخية، ولا إصلاح تلقائي لأرصدة قديمة، ولا تغيير
في إعدادات ضريبية غير معتمدة. الفواتير القديمة تحتفظ بأساس تكلفتها المسجل.

---

## 9. نتائج التحقق

### الاختبارات

| الأمر | النتيجة |
|---|---|
| `.\scripts\dev.ps1 -m pytest -q` | **نجح** — `419 passed in 689.31s (0:11:29)` |
| `.\scripts\dev.ps1 -m ruff check src tests` | **نجح** — `All checks passed!` |
| `.\scripts\dev.ps1 -m ruff format --check src tests` | **نجح** — `105 files already formatted` |
| `.\scripts\dev.ps1 -m mypy src` | **نجح** — `Success: no issues found in 71 source files` |

### اختبارات الانحدار المضافة لهذه الجولة

```text
tests/unit/test_pricing_allocation.py                    8 passed
tests/integration/test_fin01_returns.py                 10 passed
tests/integration/test_fin02_financial_reports.py        8 passed
tests/integration/test_sec01_cost_visibility.py          3 passed
tests/integration/test_inv_a01_purchase_returns.py       4 passed
tests/integration/test_inv_a02_purchase_discounts.py     8 passed
tests/unit/test_clock_guard.py                           3 passed
tests/integration/test_clk01_clock_integrity.py          4 passed
tests/integration/test_sec02_sec06_security.py          12 passed
```

### اختبار الانحدار الجديد

```text
tests/integration/test_expiry_lifecycle_closure.py::test_void_quarantines_batch_that_expired_during_an_open_shift
```

- قبل الإصلاح: `FAILED` — `assert 'active' == 'quarantined'`.
- بعد الإصلاح: `1 passed`.

---

## 10. مصفوفة القرارات المطلوبة

| المعرّف | الملاحظات المرتبطة | القرار المطلوب | من | الحالة |
|---|---|---|---|---|
| OD-32 | CLK-01/02 | اعتماد عتبات سلامة الساعة ميدانيًا (التنفيذ مكتمل) | المالك | مفتوح للاعتماد الميداني |
| OD-33 | FIN-01 | توزيع خصم الفاتورة نسبيًا — **نُفذ** | المالك + محاسب | مغلق |
| OD-34 | INV-A-01/02/04/05، FIN-04 | INV-A-01/INV-A-02 منفذان؛ يبقى WAC بعد المرتجع/التسوية والسداد الزائد | محاسب | جزئي |
| OD-35 | FIN-02/03/05 | تقارير تفصل الإجمالي/الصافي — **نُفذ** | محاسب + مالك | مغلق |
| OD-36 | SEC-01/06 | حجب التكلفة وحراسة القراءة — **نُفذ** | المالك + مراجعة تقنية | مغلق |
| OD-37 | SEC-02/03/04/05 | تدقيق الدخول وكلمة المرور والاستعادة والسلسلة — **نُفذ** | المالك + مراجعة تقنية | مغلق |
| OD-38 | DOC-01/02/03 | إعادة ترقيم INV/ADR وتوضيح `cost_variance` | مراجعة تقنية | مفتوح |
| OD-39 | INV-A-02، FIN-07 | معالجة ضريبة الشراء في تكلفة الاقتناء | محاسب | مفتوح |

---

## 11. الحكم النهائي على التدقيق

- **سلامة المخزون:** جيدة بعد إصلاح D-10 وINV-A-01/INV-A-02؛ لا مسار معروف لبيع منتهٍ.
  تبقى مخاطر WAC بعد مرتجع الشراء/التسوية (INV-A-04/05) وقرار الضريبة (OD-39) مفتوحة،
  ولا تمنع Pilot 0 المخبري.
- **الحسابات:** FIN-01 وFIN-02/FIN-05 مغلقة: الاسترداد يحترم الخصم والمدفوع، والتقارير تفصل
  الإجمالي/الخصومات/الصافي/COGS/المرتجعات. تبقى OD-21/OD-30 للاعتماد المحاسبي النهائي.
- **الصلاحيات:** SEC-01…SEC-07 مغلقة في هذه الجولة؛ الحجب في الخدمة لا في الواجهة، والقراءة
  محمية، والتدقيق محمي بـTriggers وسلسلة تُتحقق عند البدء وتُعرض للمدقق.
- **الساعة:** CLK-01 منفذ مع حد موثق (الوصول المباشر لـSQLite)، ويبقى اعتماد العتبات ميدانيًا.
- **النسخ الاحتياطي:** جيد ومُختبر، والاستعادة تُنسب للمنفذ ولا تتطلب `ADMIN_BACKUP`.
- **التوثيق:** حُدثت `OPEN_DECISIONS.md` إلى 2.5 بإغلاق OD-33/35/36/37 وإضافة OD-39؛
  يبقى DOC-01/02/03 (إعادة ترقيم INV/ADR) وDOC-05.

**الحكم:** موانع Pre-Pilot المالية والأمنية المحددة في هذه الجولة مغلقة. لا يُبدأ Pilot ميداني
قبل مراجعة صاحب المشروع وتوجيه ChatGPT، وقبل اعتماد OD-39 الضريبي إذا دخلت الضريبة نطاق
التشغيل الفعلي. أما Pilot 0 المخبري (بيانات تجريبية فقط) فمسموح من ناحية هذه البنود.

# تقرير إغلاق موانع Pre-Pilot — PharmaDesk

| البيان | القيمة |
|---|---|
| الملف | `docs/PRE_PILOT_CLOSURE_REPORT.md` |
| الإصدار | 1.0 |
| التاريخ | 2026-11-04 |
| النطاق | FIN-01، SEC-01، CLK-01، FIN-02/FIN-05، INV-A-01، INV-A-02، SEC-02…SEC-07 |
| الحالة | **موانع Pre-Pilot المحددة مغلقة آليًا** — لم يبدأ أي Pilot ميداني |
| البوابة | `pytest` 419 ناجحًا، `ruff check`، `ruff format --check`، `mypy src` |

> هذا التقرير يوثق ما نُفذ ونتائج التحقق. لا يعد تصريحًا بجاهزية ميدانية، ولا يبدأ
> مرحلة جديدة. القرار التالي لصاحب المشروع بعد مراجعة هذا التقرير وتوجيه ChatGPT.

---

## 1. FIN-01 — استرداد المرتجع مع خصم الفاتورة

**الحالة:** مغلق.

- يُوزَّع `Sale.invoice_discount` على بنود الفاتورة بنسبة قيمة كل بند قبل الخصم.
- التوزيع يستخدم طريقة أكبر البواقي (`allocate_proportionally`) مع ترتيب تعادل ثابت،
  ومجموع الأنصبة يساوي الخصم بالضبط.
- صافي البند = `line_total - نصيبه من خصم الفاتورة`، والاسترداد يُحسب من هذا الصافي.
- الاسترداد النقدي لا يتجاوز `sale.paid_total - مجموع المدفوعات الخارجة`.
- الفاتورة غير المدفوعة تُخفض مديونيتها أولًا، والمدفوع مسبقًا/الدفعات المتقدمة
  والتحصيلات والمرتجعات المتكررة مدعومة.
- يُمنع تكرار استرداد نفس الكمية، وتُحفظ تفاصيل التوزيع في `Audit`.
- البيانات القديمة التي استردت القيمة قبل الخصم تُثبَّت عند صفر بدل الاسترداد المزدوج.

**الأدلة:**

```text
tests/unit/test_pricing_allocation.py                 8 passed
tests/integration/test_fin01_returns.py              10 passed
```

---

## 2. SEC-01 — حجب تكلفة الشراء عن غير المصرح

**الحالة:** مغلق.

- الحجب في طبقة Application Service عبر `REPORTS_COST`، وليس بإخفاء عناصر UI.
- `cost_wac` و`unit_cost` و`total_stock_value` و`cost_total` وغيرها لا تظهر لمن لا
  يملك الصلاحية.
- قراءات فواتير الشراء والموردين تتطلب `PURCHASES_POST` أو `PURCHASES_RETURN` أو
  `REPORTS_COST`.
- تمت مراجعة الأصناف والمخزون والتقارير والبحث والتفاصيل، واختبار كاشير/صيدلي/مدير/
  مستخدم بلا صلاحية مع استدعاء الخدمة مباشرة.

**الأدلة:**

```text
tests/integration/test_sec01_cost_visibility.py       3 passed
tests/integration/test_sec02_sec06_security.py       12 passed
```

---

## 3. CLK-01 — كشف رجوع ساعة النظام

**الحالة:** مغلق آليًا، ويبقى اعتماد العتبات ميدانيًا.

- `ClockGuard` يحفظ HWM لـUTC واليوم المحلي و`last_offset` في `app_meta`.
- كشف رجوع الجلسة عبر `time.monotonic()`، ورجوع إعادة التشغيل عبر مقارنة UTC/HWM.
- حالات `ok`/`suspect`/`blocked` مع ترقية دائمة عند تجاوز العتبات.
- عند الشك: حظر البيع/الصرف/الاستلام/التسويات الموجبة/التحصيل/فتح وردية، مع السماح
  بالقراءة والتقارير والنسخ الاحتياطي وإغلاق وردية قائمة.
- لا توجد صلاحية عادية تتجاوز الحظر.
- التصحيح يتطلب `ADMIN_SETTINGS` + سببًا موثقًا (≥10 أحرف) + مصدر تحقق، ويحجر
  التشغيلات الواقعة في النافذة المتنازع عليها.
- الحماية كشفية: مدير يملك وصولًا مباشرًا لملف SQLite يمكنه العبث، وهذا حد موثق.

**الأدلة:**

```text
tests/unit/test_clock_guard.py                        3 passed
tests/integration/test_clk01_clock_integrity.py       4 passed
```

---

## 4. FIN-02 / FIN-05 — تقارير الأرباح والمرتجعات

**الحالة:** مغلق.

- لا يُعرض رقم أرباح كصافي مع تجاهل الخصومات أو المرتجعات.
- `financial_summary` يفصل: إجمالي المبيعات، خصم البنود، خصم الفاتورة، صافي المبيعات،
  COGS، مرتجعات المبيعات النقدية والآجلة، قيمة المرتجع الدفترية، إجمالي الربح،
  المصروفات، صافي الربح.
- عكس تكلفة المرتجع يعتمد على `SaleItemBatch.unit_cost_base` المسجل وقت البيع، لا
  WAC الحالي، لمنع الاحتساب المزدوج.
- تقارير المرتجعات النقدية والآجلة والتحصيلات مستقلة.
- نقص البيانات التاريخية يُعرض كتحذير بدل اختراع رقم، و«مجمل الربح» لا يُسمى
  «صافي ربح».

**الأدلة:**

```text
tests/integration/test_fin02_financial_reports.py     8 passed
```

---

## 5. INV-A-01 — حد مرتجع الشراء التراكمي

**الحالة:** مغلق.

- إجمالي مرتجعات بند الشراء التراكمية ≤ الكمية المستلمة فعليًا بعد خصم المرتجعات
  السابقة.
- الفحص داخل معاملة `create_return` بعد flush، ويجمع البنود المكررة في الطلب نفسه.
- الكتابة الأولى تأخذ قفل SQLite، فلا يتجاوز طلبان متزامنان الحد.
- فشل أي مرتجع يترك الكمية ورصيد المورد كما كانا (Rollback كامل).

**الأدلة:**

```text
tests/integration/test_inv_a01_purchase_returns.py    4 passed
```

---

## 6. INV-A-02 — خصومات الشراء في تكلفة المخزون

**الحالة:** مغلق جزئيًا — الخصومات مغلقة، والضريبة معلقة بقرار محاسبي.

- خصم بند الشراء وخصم الفاتورة يُطرحان من قيمة الاقتناء قبل حساب تكلفة الوحدة
  الأساسية وWAC.
- خصم الفاتورة يُوزَّع على البنود بنسبة صافي قيمة كل بند بطريقة أكبر البواقي.
- مرتجع الشراء يستخدم التكلفة الصافية المسجلة، لا السعر قبل الخصم.
- الضريبة **لا** تُضاف إلى التكلفة: النموذج يسجل `tax_total` فقط ولا يميز القابلة
  للاسترداد من غيرها. لا نسبة مفترضة ولا تغيير في إعدادات ضريبية غير معتمدة.
- تُسجل تفاصيل أساس التكلفة في Audit، وتُوثق المعالجة الضريبية المعلقة في OD-39.
- الفواتير التاريخية لا تُعاد كتابتها؛ أي مرتجع لها يستخدم تكلفتها المسجلة أصلًا.

**الأدلة:**

```text
tests/integration/test_inv_a02_purchase_discounts.py  8 passed
```

---

## 7. SEC-02…SEC-07 — أمن الدخول والتدقيق والقراءة

**الحالة:** مغلقة.

- **SEC-02:** تدقيق `auth.login_success` و`auth.login_failed` و`auth.login_blocked`
  و`auth.account_locked` مع سبب.
- **SEC-03:** `must_change_password` مفروض في `require()` لكل عملية محمية، ويُستثنى
  تغيير كلمة المرور فقط؛ الواجهة تمنع فتح التطبيق قبل التغيير.
- **SEC-04:** الاستعادة تتطلب `ADMIN_RESTORE` وحده، وتنشئ نسخة ما قبل الاستعادة
  داخليًا، وتُسجل باسم المنفذ ودوره و`user_id`.
- **SEC-05:** Triggers تمنع `UPDATE`/`DELETE` على `audit_log`، وتُتحقق سلسلة التجزئة
  عند البدء، مع حد موثق للوصول المباشر لملف SQLite.
- **SEC-06:** كل Use Case قراءة محمي بـ`require`/`require_any`، ولم يبق مسار
  `actor=None` في Catalog/Inventory/Sales.
- **SEC-07:** صفحة «سجل التدقيق» مرتبطة بـ`ADMIN_AUDIT` وتعرض السلسلة ونتيجة التحقق،
  مع تحذير في شريط الحالة عند كسرها.

**الأدلة:**

```text
tests/integration/test_sec02_sec06_security.py       12 passed
tests/integration/test_ui.py                         25 passed (مع اختبارات دورة الصلاحية)
```

---

## 8. الملفات المتغيرة

**Domain / Application:**

- `src/pharmadesk/domain/pricing.py` — توزيع الخصم والتناسب والتقريب.
- `src/pharmadesk/domain/clock.py` — عقد الساعة وحالاتها.
- `src/pharmadesk/application/clock_guard.py` — HWM/Monotonic/الحظر/التصحيح.
- `src/pharmadesk/application/sales_service.py` — FIN-01 والمرتجعات.
- `src/pharmadesk/application/purchasing_service.py` — INV-A-01/INV-A-02 وWAC.
- `src/pharmadesk/application/report_service.py` — FIN-02/FIN-05.
- `src/pharmadesk/application/catalog_service.py`
- `src/pharmadesk/application/inventory_service.py`
- `src/pharmadesk/application/customer_service.py`
- `src/pharmadesk/application/cash_service.py`
- `src/pharmadesk/application/settings_service.py`
- `src/pharmadesk/application/backup_service.py`
- `src/pharmadesk/application/audit.py`
- `src/pharmadesk/application/audit_service.py`
- `src/pharmadesk/application/auth_service.py`
- `src/pharmadesk/application/permissions.py`
- `src/pharmadesk/application/dto.py`
- `src/pharmadesk/bootstrap/container.py`
- `src/pharmadesk/infrastructure/persistence/session.py`

**UI:**

- `src/pharmadesk/ui/main_window.py`
- `src/pharmadesk/ui/login.py`
- `src/pharmadesk/ui/pages/audit.py`
- `src/pharmadesk/ui/pages/backup.py`
- `src/pharmadesk/ui/pages/reports.py`
- `src/pharmadesk/ui/pages/purchases.py`
- `src/pharmadesk/ui/pages/products.py`
- `src/pharmadesk/ui/pages/inventory.py`
- `src/pharmadesk/ui/pages/pos.py`
- `src/pharmadesk/ui/pages/purchases.py`

**Tests / Docs:**

- `tests/unit/test_pricing_allocation.py` (جديد)
- `tests/unit/test_clock_guard.py` (جديد)
- `tests/integration/test_fin01_returns.py` (جديد)
- `tests/integration/test_fin02_financial_reports.py` (جديد)
- `tests/integration/test_sec01_cost_visibility.py` (جديد)
- `tests/integration/test_inv_a01_purchase_returns.py` (جديد)
- `tests/integration/test_inv_a02_purchase_discounts.py` (جديد)
- `tests/integration/test_clk01_clock_integrity.py` (جديد)
- `tests/integration/test_sec02_sec06_security.py` (جديد)
- `tests/support.py` وتحديثات اختبارات UI/التقارير/النسخ/الدورة.
- `docs/PRE_PILOT_AUDIT.md` (1.1)، `docs/PILOT_READINESS_REPORT.md` (1.1)،
  `docs/OPEN_DECISIONS.md` (2.5).

---

## 9. الاختبارات ونتائجها

**البوابة الكاملة:**

```text
.\scripts\dev.ps1 -m pytest -q
419 passed in 689.31s (0:11:29)
```

**اختبارات الموانع المغلقة:**

| المجموعة | العدد | النتيجة |
|---|---:|---|
| FIN-01 (unit + integration) | 18 | ناجحة |
| SEC-01 | 3 | ناجحة |
| INV-A-01 | 4 | ناجحة |
| INV-A-02 | 8 | ناجحة |
| CLK-01 (unit + integration) | 7 | ناجحة |
| FIN-02/FIN-05 | 8 | ناجحة |
| SEC-02…SEC-06 | 12 | ناجحة |
| UI + دورة الصلاحية | 25 | ناجحة |

**ملاحظات:**

- لا حذف أو تعديل لمعاملات تاريخية.
- لا إصلاح تلقائي لأرصدة تاريخية.
- لا تغيير في إعدادات ضريبية غير معتمدة.
- لا Dependencies جديدة، ولا Production DB/EXE/Installer.

---

## 10. نتائج الأدوات

| الأداة | الأمر | النتيجة |
|---|---|---|
| pytest | `.\scripts\dev.ps1 -m pytest -q` | **419 passed** |
| ruff check | `.\scripts\dev.ps1 -m ruff check src tests` | **All checks passed!** |
| ruff format | `.\scripts\dev.ps1 -m ruff format --check src tests` | **105 files already formatted** |
| mypy | `.\scripts\dev.ps1 -m mypy src` | **Success: no issues found in 71 source files** |

---

## 11. المشاكل المتبقية وشدتها

| البند | الشدة | الأثر | ما يلزم |
|---|---|---|---|
| OD-39 — ضريبة الشراء في التكلفة | **High إن دخلت الضريبة نطاق التشغيل** | تكلفة المخزون قد تنقص/تزيد إن كانت الضريبة غير قابلة للاسترداد | قرار محاسب: نوع الضريبة ومعالجتها قبل الاعتماد المالي |
| OD-21 — اعتماد WAC والتقريب | Medium | التقارير المالية غير معتمدة محاسبيًا | توقيع/اعتماد محاسب |
| OD-30 — فروق العجز والتسوية | Medium | `cost_variance` غير منفذ | قرار محاسبي |
| INV-A-03/04/05 — WAC بعد التسوية/مرتجع الشراء | Medium | قد يبقى WAC غير معاد الحساب في سيناريوهات غير شائعة | قرار محاسبي وتنفيذ لاحق |
| FIN-03 — تعريف `credit_total` | Medium | قد يُفسر «آجل اليوم» أو «صافي الآجل» | توضيح سياسة العرض |
| FIN-04 — سداد مورد غير مخصص بالكامل | Medium | جزء من السداد يبقى بلا تخصيص | قرار سياسة الدفع الزائد |
| CLK-02 — تغطية كل الكتابات الزمنية | Medium | بعض الطوابع تستخدم UTC مباشرة | توحيد تدريجي |
| OD-32 — اعتماد عتبات الساعة ميدانيًا | Medium | العتبات منفذة لكن غير معتمدة ميدانيًا | تجربة ميدانية/قرار مالك |
| حماية SQLite المباشرة | Medium | يمكن إسقاط Trigger بالوصول المباشر | حد موثق؛ الحماية ليست ضد مدير الملف |
| DOC-01/02/03 — ترقيم INV/ADR | Low | ارتباك توثيقي | تصحيح قبل التسليم |

**ما لا يمنع Pilot 0 المخبري:** كل ما سبق، بشرط استخدام بيانات صناعية وعدم الاعتماد
على أرقام ضريبية أو WAC رسمية.

---

## 12. قرار Pilot 0 المخبري

**نعم — Pilot 0 المخبري مسموح** من ناحية الموانع المغلقة في هذا التقرير، على بيانات
صناعية فقط، وبعد مراجعة صاحب المشروع.

**لا — Pilot ميداني أو مرحلة تالية لا يبدأ الآن.** الأسباب:

1. طلب صاحب المشروع التوقف بعد التقرير لمراجعة ChatGPT.
2. OD-39 الضريبي وOD-21/OD-30 المحاسبيان ما زالا مفتوحين.
3. الأجهزة والبيانات الحقيقية غير جاهزة، وأي «نجاح» بدونها ليس نجاحًا ميدانيًا.
4. اعتماد عتبات الساعة ميدانيًا لم يتم بعد.

**الحالة الرسمية: موانع Pre-Pilot مغلقة آليًا؛ Pilot 0 المخبري مسموح؛ لا Pilot ميداني.**

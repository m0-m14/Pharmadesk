# تقرير إصلاح دورة حياة الإغلاق عند شاشة الدخول — PharmaDesk

| البيان | القيمة |
|---|---|
| الملف | `docs/LOGIN_SHUTDOWN_FIX_REPORT.md` |
| الإصدار | 1.0 |
| التاريخ | 2026-11-05 |
| النطاق | إغلاق Login، إلغاء First Run، Logout، إغلاق MainWindow، Mutex، BAT |
| الحالة | **مغلق آليًا** — لم يُعدّل BAT ولم تُفتح قاعدة البيانات الحقيقية |
| الاختبارات المستهدفة | `9 passed` |
| البوابة الكاملة | `427 passed, 1 failed` — الفشل اختبار عزلة قديم متعارض مع وجود قاعدة البيانات الحقيقية (انظر §7) |
| التحقق الساكن | `ruff check` ناجح، `ruff format --check` 108 ملفًا، `mypy src` 71 ملفًا |

> هذا التقرير يوثق الإصلاح والاختبارات فقط. لم يبدأ Pilot ميداني، ولم تُضف ميزات،
> ولم تُعدّل قواعد العمل أو الصلاحيات أو التنقل. القرار التالي لصاحب المشروع بعد
> المراجعة وتوجيه ChatGPT.

---

## 1. الخلاصة

أُصلح الخلل الذي كان يُبقي عملية `python.exe` حية بعد إغلاق شاشة تسجيل الدخول دون
تسجيل دخول، وأصبح التطبيق ينهي نفسه بشكل سليم في جميع المسارات المطلوبة:

1. إغلاق شاشة الدخول قبل الدخول → إنهاء التطبيق.
2. إلغاء إنشاء أول مستخدم → إنهاء التطبيق.
3. نجاح الدخول → فتح النافذة الرئيسية.
4. Logout → العودة لشاشة الدخول دون إنهاء التطبيق.
5. إغلاق النافذة الرئيسية → إنهاء التطبيق.
6. لا عمليات Python معلقة بعد أي مسار إغلاق.
7. لم يتغير أي سلوك تنقل أو صلاحية أو قاعدة عمل.

---

## 2. السبب الجذري (مُتحقق منه، لا مفترض)

الوصف السابق في تقرير BAT كان **صحيحًا في جوهره**، وتم تأكيده عمليًا:

```python
def start(self) -> int:
    self.app.setQuitOnLastWindowClosed(False)
    self.show_login()  # يشغّل حلقة أحداث متداخلة عبر dialog.exec()
    return self.app.exec()  # كان يبدأ دائمًا، حتى بعد إلغاء الدخول
```

- `LoginDialog.exec()` يشغّل **حلقة أحداث متداخلة (nested event loop)** خاصة بالمربع.
- عند إلغاء الدخول تُغلق النافذة ويعود `exec()` بالنتيجة `Rejected`.
- في الكود القديم كان `show_login()` يستدعي `app.quit()` ثم يعود، وبعدها يدخل
  `start()` في `app.exec()` **بلا أي نافذة**.
- لأن `setQuitOnLastWindowClosed(False)`، لا يوجد ما يُنهي حلقة الأحداث الرئيسية،
  فتظل العملية حية بلا واجهة، وينتظر ملف BAT إلى ما لا نهاية.

**دليل عملي قبل الإصلاح:** أُغلقت شاشة الدخول عبر Win32/UIAutomation، فاختفت النافذة
وبقي `python.exe` حيًا (`app_exited=False`)، ثم أُنهي قسرًا وأعاد المشغّل الرمز `1`.

الاستدعاء `app.quit()` **قبل** بدء `app.exec()` لا يوقف حلقة لم تبدأ بعد؛ لذلك كان
الحل الصحيح هو **عدم الدخول في الحلقة أصلًا** عند رفض الدخول الأولي.

---

## 3. الإصلاح

الملف الوحيد المعدل في كود التطبيق: `src/pharmadesk/__main__.py`.

### 3.1 تغييرات `ApplicationRunner`

- `start()`:
  - يضبط `setQuitOnLastWindowClosed(False)` كما كان.
  - يستدعي `show_login()`؛ إذا أرجع `False` **يعيد `0` مباشرة دون استدعاء
    `app.exec()`**.
  - إذا نجح الدخول يدخل `app.exec()` كالمعتاد.
- `show_login() -> bool`:
  - يعيد `False` إذا رُفض `LoginDialog`.
  - عند القبول ينشئ `MainWindow` ويوصل `logout_requested` و`closed` كما كان.
- `logout()`:
  - كما كان: `mark_logging_out()` ثم `close()` ثم `deleteLater()` ثم
    `container.logout()`.
  - يجدول `_show_login_after_logout()` عبر `QTimer.singleShot(0, ...)`.
- `_show_login_after_logout()` **جديد**:
  - يعيد استدعاء `show_login()`.
  - إذا رُفض الدخول **بعد** Logout يستدعي `app.quit()`، لأن حلقة الأحداث الرئيسية
    تكون قائمة فعلًا في هذه الحالة.

### 3.2 ما لم يتغير

- لا تغيير في `LoginDialog`، ولا في `MainWindow`، ولا في التنقل أو الصلاحيات أو
  قواعد العمل.
- لا تغيير في `QApplication.setQuitOnLastWindowClosed(False)` نفسه.
- `main()` ما زال يغلق الحاوية في `finally` عبر `container.close()`، لذا تُغلق
  قاعدة البيانات وملفات WAL/SHM بشكل نظيف عند كل مسار خروج.

---

## 4. الملفات المضافة أو المعدلة

| الملف | النوع | الغرض |
|---|---|---|
| `src/pharmadesk/__main__.py` | معدّل | الإصلاح الأساسي لدورة حياة Login/Logout/`app.exec()` |
| `tests/integration/test_login_lifecycle.py` | جديد | اختبارات منطق دورة الحياة (5 حالات) |
| `tests/integration/_login_lifecycle_harness.py` | جديد | Harness حقيقي لـQt inside subprocess |
| `tests/integration/test_login_lifecycle_process.py` | جديد | اختبارات Subprocess وBAT وMutex (4 حالات) |
| `docs/LOGIN_SHUTDOWN_FIX_REPORT.md` | جديد | هذا التقرير |

**لم يُعدّل:** `تشغيل PharmaDesk.bat`، `scripts/dev.ps1`، قاعدة البيانات،
أو أي إعداد. لم تُضف Dependencies، ولم يُنشأ EXE أو Installer.

---

## 5. اختبارات Regression المضافة

### 5.1 اختبارات المنطق — `test_login_lifecycle.py`

تستخدم `RecordingApp` و`FakeWindow`/`FakeContainer` لعزل دورة الحياة عن Qt:

| الاختبار | ما يثبته |
|---|---|
| `test_cancelled_login_does_not_start_event_loop[True]` (First Run) | رفض إنشاء أول مستخدم يعيد `0` ولا يستدعي `app.exec()` ولا `app.quit()` |
| `test_cancelled_login_does_not_start_event_loop[False]` | رفض الدخول العادي يعيد `0` ولا يدخل الحلقة |
| `test_accepted_login_opens_main_window_and_enters_event_loop` | القبول يفتح النافذة ويدخل الحلقة، وإغلاقها يستدعي `quit` |
| `test_logout_returns_to_login_without_quitting_application` | Logout يغلق النافذة ويعيد فتح Login دون `quit` |
| `test_cancelled_login_after_logout_quits_application` | رفض Login بعد Logout يستدعي `app.quit()` لأن الحلقة قائمة |

### 5.2 اختبارات العملية الحقيقية — `_login_lifecycle_harness.py` + `test_login_lifecycle_process.py`

Harness يشغّل `QApplication` حقيقيًا في **subprocess منفصل** بـ`QT_QPA_PLATFORM=offscreen`
مع مساحة عمل معزولة (`tmp_path`)، وله مؤقّت أمان 10 ثوانٍ يُنهي السيناريو بالرمز `7`
إن لم يحدث شيء. السيناريوهات:

| السيناريو | التسلسل | المتوقع |
|---|---|---|
| `cancel` | إلغاء شاشة الدخول | رمز `0` دون تعليق |
| `logout_cancel` | Login → Logout → إلغاء شاشة الدخول | رمز `0` |
| `main_close` | Login → إغلاق النافذة الرئيسية | رمز `0` |

كما يضم الملف اختبار BAT آليًا:

- يشغّل `تشغيل PharmaDesk.bat --version` **مرتين متتاليتين**.
- يثبت أن BAT يعيد التحكم، ويطبع `PharmaDesk 0.1.0`، ويعيد `0`.
- إعادة التشغيل الفورية تثبت أن **Mutex** المشغّل تحرر بعد الخروج الطبيعي.

### 5.3 اختبار GUI الحقيقي (سكربت مؤقت، ليس ضمن pytest)

لأن أتمتة نوافذ Windows عبر UIAutomation غير مناسبة لبيئة CI، نُفّذ اختبار رسومي
حقيقي منفصل، ثم حُذفت ملفاته المؤقتة. استخدم:

- ملف BAT الفعلي `تشغيل PharmaDesk.bat`.
- `.venv` الفعلي و`scripts\dev.ps1`.
- نسخة من `src` **بعد الإصلاح** تحت `.tmp\launcher-lifecycle\src` عبر `PYTHONPATH`.
- قاعدة بيانات معزولة داخل `.tmp\launcher-lifecycle\.devdata`.
- Win32 `CloseMainWindow` وUIAutomation لملء الدخول والضغط على الزر.

النتائج الفعلية (كلها PASS):

```text
cancel-login-1: close login -> python exited=True
                BAT exited code=0 + "تم إغلاق PharmaDesk."
cancel-login-2: relaunch reached login (mutex released)
                BAT exited code=0 + completion message
seed:           admin created in isolated DB (seeded False)
login-close-main: 2 edits + 1 button -> main window opened
                close main -> exited=True
                BAT exited code=0 + completion message
relaunch-after-main: reached login (mutex released)
                BAT exited code=0 + completion message
root_data_after=1  (unchanged)
isolated_data_after=1
failures=0
```

> هذا اختبار آلي للواجهة الحقيقية (نوافذ Win32 فعلية)، وليس مراجعة بصرية بشرية.
> لم يُجرَّب الإدخال اليدوي أو DPI أو شاشة فيزيائية.

---

## 6. نتائج التحقق النهائية

### 6.1 الاختبارات المستهدفة

```text
.\scripts\dev.ps1 -m pytest tests\integration\test_login_lifecycle.py `
                   tests\integration\test_login_lifecycle_process.py -q
9 passed in 30.20s
```

### 6.2 البوابة الكاملة

```text
.\scripts\dev.ps1 -m pytest -q
427 passed, 1 failed in 734.79s
```

الاختبار الفاشل الوحيد: `tests/integration/test_path_isolation.py::test_no_database_file_was_created`
— تفاصيله ومعالجته في §7.

### 6.3 الفحوص الساكنة

```text
.\scripts\dev.ps1 -m ruff check src tests        -> All checks passed!
.\scripts\dev.ps1 -m ruff format --check src tests -> 108 files already formatted
.\scripts\dev.ps1 -m mypy src                    -> Success: no issues in 71 source files
```

### 6.4 سلامة قاعدة البيانات الحقيقية وملف BAT

| العنصر | قبل المهمة | بعد المهمة |
|---|---|---|
| `pharmadesk.db` الحجم | 593,920 | 593,920 |
| آخر تعديل | `2026-11-04T17:42:37` | `2026-11-04T17:42:37` |
| SHA-256 | `139EEA51…5813A765` | `139EEA51…5813A765` |
| عدد ملفات `.devdata\data` | 1 | 1 |
| BAT SHA-256 | `A310F29A…B62C7C63` | `A310F29A…B62C7C63` |

قاعدة البيانات الحقيقية لم تُفتح بواسطة التطبيق في هذه المهمة، ولم تُنشأ أو تُحذف
أي بيانات. اختبارات GUI استخدمت نسخة معزولة فقط.

---

## 7. الفشل الوحيد في البوابة الكاملة (قائم مسبقًا، ليس من الإصلاح)

```python
def test_no_database_file_was_created() -> None:
    for base in (PROJECT_ROOT / ".devdata", PROJECT_ROOT / "src"):
        assert not list(base.rglob("*.db"))  # <-- يفشل
    assert not any((PROJECT_ROOT / ".devdata" / "data").iterdir())
```

- الاختبار يفترض أن مساحة العمل لا تحتوي **أي** قاعدة بيانات إطلاقًا.
- الواقع: قاعدة البيانات الحقيقية موجودة في `.devdata\data\pharmadesk.db` بتاريخ
  `2026-11-04 17:42:37`، أي **قبل** تعديلات هذه المهمة (`__main__.py` عُدّل
  `2026-11-05 08:20`).
- لذلك الفشل ناتج عن حالة مساحة العمل، وليس عن الإصلاح أو الاختبارات الجديدة.
- اختبارات هذه المهمة لا تُنشئ أي قاعدة في جذر المشروع: عدد ملفات
  `.devdata\data` بقي `1`، وبصمة القاعدة لم تتغير (الجدول في §6.4).
- **لم يُعدَّل الاختبار**، لأن إصلاحه يتطلب إما نقل/حذف قاعدة البيانات الحقيقية
  (ممنوع صراحةً)، أو تغيير فلسفة اختبار العزل. القرار لصاحب المشروع.
- كان هذا الاختبار يمر سابقًا عندما كانت `.devdata\data` فارغة. أي تشغيل للبوابة
  على مساحة العمل الحالية سيُظهر نفس الفشل بغض النظر عن هذا الإصلاح.

---

## 8. مطابقة السلوك المطلوب

| # | المطلوب | النتيجة | الدليل |
|---|---|---|---|
| 1 | إغلاق Login قبل/أثناء `app.exec()` ينهي التطبيق | ✅ | اختبار منطقي + Harness حقيقي + GUI حقيقي |
| 2 | إلغاء First Run ينهي التطبيق | ✅ | `cancel` مع `first_run=True` + GUI حقيقي |
| 3 | نجاح الدخول يفتح النافذة الرئيسية | ✅ | اختبار القبول + Harness + GUI حقيقي |
| 4 | Logout يعود لشاشة الدخول دون إنهاء | ✅ | اختبار Logout + سيناريو `logout_cancel` |
| 5 | إغلاق النافذة الرئيسية ينهي التطبيق | ✅ | Harness `main_close` + GUI حقيقي |
| 6 | لا عمليات Python معلقة | ✅ | فحص العمليات بعد كل مسار؛ لا شيء متبقٍ |
| 7 | عدم تغيير التنقل/الصلاحيات/قواعد العمل | ✅ | التعديل محصور في `__main__.py` |

---

## 9. القيود المتبقية

1. **اختبار GUI آلي وليس بشريًا:** استُخدمت نوافذ Win32 حقيقية وUIAutomation، لكن لم
   تُجرَّب شاشة فيزيائية أو DPI أو إدخال يدوي.
2. **فشل اختبار عزلة قديم** كما في §7؛ يحتاج قرارًا من صاحب المشروع.
3. **لم يُعدّل BAT** ولم تُضف Dependencies أو EXE/Installer.
4. لم يُختبر الدخول بكلمة مرور المستخدم الحقيقي، ولم تُفتح قاعدة البيانات الحقيقية.
5. اختبارات Qt offscreen آلية؛ قد تختلف سلوكيات التركيز/الرسم عن جلسة سطح مكتب كاملة.

---

## 10. التنظيف

حُذفت كل ملفات الاختبار المؤقتة:

```text
.tmp\launcher-lifecycle\        (نسخة src المعزولة وقاعدة البيانات)
.tmp\launcher-lifecycle-run\    (مخرجات BAT)
.tmp\gui-lifecycle-test.ps1
.tmp\test_bat_invocation.py
```

ولم تبقَ أي عملية `python.exe` أو ملفات `launcher-*` أو `gui-lifecycle-*`.
ملفات `.tmp` السابقة غير المتعلقة بالمهمة تُركت كما هي.

---

## 11. التوصية

الإصلاح مكتمل ومُتحقق منه آليًا ورسوميًا. يُقترح:

- إبقاء `test_no_database_file_was_created` كما هو واتخاذ قرار منفصل بشأنه
  (مثلاً: فحص أن البوابة لم تُنشئ ملفات جديدة بدل افتراض مساحة عمل فارغة).
- إبقاء BAT دون تعديل.
- الانتقال إلى مراجعة صاحب المشروع وتوجيه ChatGPT قبل أي خطوة تالية.

**توقف العمل هنا بانتظار المراجعة.**

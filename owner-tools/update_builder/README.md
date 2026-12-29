# أداة تحديث البرنامج الموقّع (`update_builder`)

هذه الأداة خاصّة بالمالك فقط، تعمل من حاسوب المالك وتبني ملف تحديث واحدًا
`PharmaDesk-Update-<الإصدار>.zip` يمكن إرساله للصيدلية (مثلًا عبر WhatsApp).
تستخدم الأداة مفتاح Ed25519 منفصلًا تمامًا عن مفتاح الترخيص ومفتاح دليل
الأدوية، وتوقّع بيان التحديث (`update-manifest.json`) بنفس صيغة JSON القانونية
المستخدمة في حزم `.pdcat`.

> **تنبيه أمني:** المفتاح الخاص لتحديث البرنامج
> (`owner-tools/private-keys/update_ed25519_private.key`) لا يُشحن مع التطبيق ولا
> يُرفع إلى git. احتفظ بنسخة احتياطية آمنة منه؛ فقدانه يعني أن التطبيقات
> المثبّتة لن تستطيع التحقق من أي تحديثات جديدة بنفس المفتاح.

---

## 1) توليد مفتاح تحديث منفصل (`keygen`)

```powershell
.\.venv\Scripts\python.exe owner-tools\update_builder\cli.py keygen --key-id update-2026
```

- يحفظ البذرة الخاصة (32 بايت hex) في:
  `owner-tools/private-keys/update_ed25519_private.key` (مستثنى من git).
- يرفض الكتابة فوق مفتاح الترخيص أو مفتاح الكتالوج، ويرفض الكتابة فوق مفتاح
  تحديث موجود إلا مع `--force`.
- يطبع المفتاح العام بصيغتين جاهزتين للنسخ:
  - متغير البيئة: `PHARMADESK_UPDATE_PUBLIC_KEYS=update-2026=<64 hex>`
  - أو للتضمين الدائم في `src/pharmadesk/application/update_keys.py` داخل
    `UPDATE_PUBLIC_KEYS` (المفتاح العام الحالي مضمّن هناك بالفعل).

## 2) بناء حزمة تحديث موقّعة (`build`)

بعد بناء التطبيق (`.\packaging\build.ps1` مثلًا) يكون مجلد الإخراج
`.build\pyinstaller\PharmaDesk` جاهزًا ويحتوي على `PharmaDesk.exe` و
`PharmaDeskUpdater.exe`:

```powershell
.\.venv\Scripts\python.exe owner-tools\update_builder\cli.py build `
  --source .build\pyinstaller\PharmaDesk `
  --version 0.2.0 `
  --release-date 2026-12-29 `
  --release-notes "إصلاحات وتحسينات" `
  --output dist\updates\PharmaDesk-Update-0.2.0.zip
```

المخرجات المطبوعة تشمل الإصدار، عدد الملفات، حجم الحزمة، وبصمة SHA-256
الكاملة لملف ZIP (تُستخدم للتحقق من أن الملف لم يتغير أثناء النقل).

### قواعد الفحص الصارمة

- تجميع كل ملفات التطبيق من `--source` مع حساب SHA-256 لكل ملف.
- **استبعاد صارم لبيانات ProgramData**: يُرفض أي مصدر يحتوي على قاعدة بيانات
  (`.db` / `.sqlite` / `.pdbk`)، أو ملفات إعدادات محلية (`settings.json`،
  `.env`، `.key`، `.ini` ...)، أو أي مسار تحت `ProgramData`، أو المجلدات
  `data/`، `logs/`، `backups/`، `exports/`، `cache/`، `tmp/`، `rollback/`، أو
  `update-manifest.json` قديم. الملفات المحلية لا تُشحن داخل حزمة التحديث أبدًا.
- يجب أن يحتوي المصدر على `PharmaDesk.exe` و`PharmaDeskUpdater.exe` في الجذر.
- رفض الروابط الرمزية/الـ Junctions، ورفض الكتابة فوق `--source` نفسه.
- بعد كتابة ZIP يُعاد فتحه والتحقق الكامل من التوقيع وبصمات كل ملف عبر
  `verify_update_package` قبل اعتماد الملف الناتج.

## 3) التطبيق على جهاز الصيدلية (من داخل البرنامج)

من **الإعدادات ← حول البرنامج وتحديث النظام** يضغط المدير
**«تحديث البرنامج من ملف ZIP»** ويختار الحزمة. يعرض البرنامج نافذة تأكيد
بالإصدار الحالي والجديد وتاريخ الإصدار وملاحظات الإصدار، وبعد الضغط على
**«تأكيد التحديث الآن»**:

1. يُعاد التحقق من توقيع Ed25519 وبصمة SHA-256 لملف ZIP وكل ملفاته.
2. تُنشأ نسخة احتياطية فورية لقاعدة البيانات باسم
   `pre-update-<الإصدار>-<الوقت>.db` داخل `%PROGRAMDATA%\PharmaDesk\backups`.
3. تُنسخ الحزمة وأداة `PharmaDeskUpdater.exe` إلى مجلد مؤقت داخل
   `%LOCALAPPDATA%\PharmaDesk\updates` (خارج ProgramData) وتعمل الأداة
   بصلاحيات المسؤول (UAC)، ثم يُغلق البرنامج.
4. تنتظر الأداة خروج `PharmaDesk.exe`، تنقل ملفات التثبيت الحالية إلى مجلد
   `rollback` داخل مجلد التثبيت (مع الحفاظ على `unins*.exe/dat/msg`)، تستخرج
   الحزمة، ثم تشغّل `PharmaDesk.exe` وتنتظر مصافحة بدء تشغيل ناجحة.
5. عند نجاح بدء التشغيل يُحذف `rollback`. عند فشل الاستخراج أو بدء التشغيل
   تُستعاد ملفات النسخة السابقة تلقائيًا وتظهر رسالة عربية واضحة، ولا تُمس
   بيانات `%PROGRAMDATA%\PharmaDesk` إلا بالنسخة الاحتياطية المُنشأة قبل البدء.

راجع أيضًا `packaging/README-INSTALL.md` لقسم التحديث اليدوي.

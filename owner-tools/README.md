# أدوات المالك (owner-tools)

هذا المجلد مستثنى من git ولا يُشحن مع التطبيق. يحتوي على:

- `private-keys/` — المفاتيح الخاصة (مفتاح الترخيص `ed25519_private.key` ومفتاح
  الكتالوج `catalog_ed25519_private.key` ومفتاح تحديث البرنامج
  `update_ed25519_private.key`). لا تشاركها ولا ترفعها لأي مكان.
- `license_manager_gui.py` و `Run-License-Manager.bat` — أداة المالك الرسومية لإصدار
  تراخيص MS PharmaDesk الأوفلاين: توليد مفتاح موقع، نسخ المفتاح، نسخ رسالة واتساب جاهزة،
  التحقق من أي مفتاح، وسجل محلي للتراخيص الصادرة في `owner-tools/issued-licenses.csv`.
  شغّلها بالنقر المزدوج على `Run-License-Manager.bat` أو عبر:
  `.\.venv\Scripts\python.exe owner-tools\license_manager_gui.py`.
  الأداة ومفتاحها الخاص خارج `src/` ولا يدخلان في PyInstaller أو المثبّت أو حزمة التحديث،
  وسجل التراخيص الصادرة مستثنى من git.
- `catalog_template.csv` — قالب شيت الأدوية (Excel/CSV) بأعمدة الأداة.
- `convert_eg_drugs.py` — يحوّل `eg_drugs.csv` إلى `catalog_eg_v1.csv` بصيغة الأداة.
- `sources.json` — قائمة المصادر المرتّبة (الأساسي ثم الاحتياطي) لعملية التحديث التلقائي.
- `fetch_and_merge.py` — ينزّل من المصدر المناسب، يدمج الاحتياطي بذكاء مع أحدث حزمة،
  ويفرض Quality Gate (رفض الانخفاض الأكبر من 5% أو الملف الفارغ/التالف) قبل البناء.
- `catalog_builder/` — أداة توليد وتوقيع حزم `.pdcat` وتحديث `manifest.json`.
  راجع الدليل الكامل: [`catalog_builder/README.md`](catalog_builder/README.md).
- `update_builder/` — أداة بناء وتوقيع ملف تحديث البرنامج اليدوي
  `PharmaDesk-Update-<الإصدار>.zip` بمفتاح Ed25519 منفصل. الحزمة تحتوي ملفات
  التطبيق فقط ولا تتضمن أي بيانات ProgramData أو قواعد بيانات أو إعدادات محلية.
  راجع الدليل الكامل: [`update_builder/README.md`](update_builder/README.md).

بداية سريعة:

```powershell
.\.venv\Scripts\python.exe owner-tools\catalog_builder\cli.py keygen --key-id catalog-2026
.\.venv\Scripts\python.exe owner-tools\catalog_builder\cli.py build --input .\catalog.xlsx --kind snapshot --output .\dist\catalog\packages\catalog-0001.pdcat --manifest .\dist\catalog\manifest.json --key-id catalog-2026

.\.venv\Scripts\python.exe owner-tools\update_builder\cli.py keygen --key-id update-2026
.\.venv\Scripts\python.exe owner-tools\update_builder\cli.py build --source .build\pyinstaller\PharmaDesk --version 0.2.0 --release-date 2026-12-29 --release-notes "ملاحظات الإصدار" --output .\dist\updates\PharmaDesk-Update-0.2.0.zip
```

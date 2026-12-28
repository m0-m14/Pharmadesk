# أدوات المالك (owner-tools)

هذا المجلد مستثنى من git ولا يُشحن مع التطبيق. يحتوي على:

- `private-keys/` — المفاتيح الخاصة (مفتاح الترخيص `ed25519_private.key` ومفتاح
  الكتالوج `catalog_ed25519_private.key`). لا تشاركها ولا ترفعها لأي مكان.
- `catalog_template.csv` — قالب شيت الأدوية (Excel/CSV) بأعمدة الأداة.
- `convert_eg_drugs.py` — يحوّل `eg_drugs.csv` إلى `catalog_eg_v1.csv` بصيغة الأداة.
- `sources.json` — قائمة المصادر المرتّبة (الأساسي ثم الاحتياطي) لعملية التحديث التلقائي.
- `fetch_and_merge.py` — ينزّل من المصدر المناسب، يدمج الاحتياطي بذكاء مع أحدث حزمة،
  ويفرض Quality Gate (رفض الانخفاض الأكبر من 5% أو الملف الفارغ/التالف) قبل البناء.
- `catalog_builder/` — أداة توليد وتوقيع حزم `.pdcat` وتحديث `manifest.json`.
  راجع الدليل الكامل: [`catalog_builder/README.md`](catalog_builder/README.md).

بداية سريعة:

```powershell
.\.venv\Scripts\python.exe owner-tools\catalog_builder\cli.py keygen --key-id catalog-2026
.\.venv\Scripts\python.exe owner-tools\catalog_builder\cli.py build --input .\catalog.xlsx --kind snapshot --output .\dist\catalog\packages\catalog-0001.pdcat --manifest .\dist\catalog\manifest.json --key-id catalog-2026
```

# أداة بناء وتوقيع دليل الأدوية (`catalog_builder`)

أداة مالك تعمل محليًا خارج التطبيق داخل `owner-tools/catalog_builder/` لتوليد حزم
دليل الأدوية الموقّعة بصيغة `.pdcat` (سكيما v11) وتحديث `manifest.json` المتوافق مع
`GET /v1/catalog/manifest`، ثم رفع الملفات إلى استضافة ملفات ثابتة مثل Cloudflare R2
أو GitHub Pages.

> **تنبيه أمني:** المفتاح الخاص للكتالوج منفصل تمامًا عن مفتاح الترخيص. يُحفظ فقط في
> `owner-tools/private-keys/` (المجلد مستثنى من git) ولا يُشحن أبدًا مع البرنامج ولا
> يُرفع إلى الاستضافة. احتفظ بنسخة احتياطية آمنة منه خارج الجهاز.

---

## 1) توليد مفتاح الكتالوج (`keygen`)

من جذر المشروع:

```powershell
.\.venv\Scripts\python.exe owner-tools\catalog_builder\cli.py keygen --key-id catalog-2026
```

- يحفظ البذرة الخاصة (32 بايت hex) في:
  `owner-tools/private-keys/catalog_ed25519_private.key`
- لا يلمس مفتاح الترخيص `owner-tools/private-keys/ed25519_private.key` ويرفض استبداله.
- لا يستبدل ملف مفتاح كتالوج موجود إلا بتمرير `--force` (بعد أخذ نسخة احتياطية).
- يطبع المفتاح العام وصيغة `CATALOG_PUBLIC_KEYS` الجاهزة:

```text
CATALOG_PUBLIC_KEYS=catalog-2026=<64 hex chars>
```

أو JSON:

```text
CATALOG_PUBLIC_KEYS={"catalog-2026":"<64 hex chars>"}
```

أو سطر بايثون للإضافة في `src/pharmadesk/application/catalog_keys.py` داخل الثابت
`CATALOG_PUBLIC_KEYS` (المفتاح العام للإنتاج `catalog-2026` مضاف بالفعل هناك).
يمكن أيضًا إضافة مفاتيح أو تجاوزها وقت التشغيل عبر متغير البيئة:

```powershell
$env:CATALOG_PUBLIC_KEYS = "catalog-2026=<64 hex chars>"
```

المفاتيح الموجودة في متغير البيئة تُدمج مع المفاتيح المدمجة وتتجاوز نفس المعرّف عند
وجوده في الاثنين. استخدم نفس `--key-id` عند البناء (`build --key-id catalog-2026`). يمكن توليد مفتاح
جديد لاحقًا بمعرّف جديد وإبقاء المفاتيح القديمة في `CATALOG_PUBLIC_KEYS` للتحقق من
الحزم القديمة.

---

## 2) تجهيز ملف البيانات (Excel أو CSV)

القالب الجاهز: `owner-tools/catalog_template.csv` (UTF-8 مع BOM، صف عناوين + أمثلة).
يُقرأ أيضًا ملف `.xlsx` (أول ورقة عمل أو ورقة `--sheet`). يجب أن يحتوي الصف الأول
على أسماء الأعمدة التالية **حرفيًا** وبنفس المجموعة (لا أعمدة ناقصة أو زائدة):

| العمود | إلزامي | المعنى |
|---|---|---|
| `global_code` | نعم | الكود العالمي للدواء (مفتاح المطابقة في المزامنة) |
| `name_ar` | نعم | الاسم العربي للدواء |
| `name_en` | لا | الاسم الإنجليزي |
| `trade_status` | نعم | `active` أو `suspended` أو `withdrawn` (تُقبل المقابلات العربية و`available` كمرادف لـ `active`) |
| `manufacturer` | نعم | اسم الشركة المصنعة (يُشتق منه كود ثابت داخل الأداة) |
| `form` | لا | الشكل الصيدلاني (أقراص، كبسولات...) |
| `strength` | لا | نص التركيز (مثل `500 mg`) |
| `ingredients` | لا | المواد الفعالة مع تركيز كل مادة |
| `unit_code` | نعم | كود داخلي للوحدة للتحقق فقط (لا يُرسل في الحزمة) |
| `unit_name_ar` | نعم | اسم الوحدة (علبة، شريط...) وفريد داخل الدواء |
| `factor_to_base` | نعم | معامل التحويل للوحدة الأساسية (عشري دقيق، 3 منازل كحد أقصى) |
| `is_base` | نعم | `true` للوحدة الأساسية (واحدة فقط لكل دواء، ومعاملها `1`) |
| `retail_price` | نعم | سعر البيع بالجنيه (نص عشري دقيق، 4 منازل كحد أقصى) |
| `barcode` | لا | باركود الوحدة (يمكن وضع أكثر من باركود بفاصل `;` أو `,` أو سطر جديد) |

### قواعد مهمة

- **وحدة واحدة = صف واحد.** الدواء متعدد الوحدات (علبة + شريط) يُكتب في عدة صفوف
  بنفس `global_code`، مع تكرار بيانات الدواء كما هي. يمكن ترك خلايا بيانات الدواء
  فارغة في الصفوف التالية لتُورَّث من الصف الأول، وأي اختلاف يُرفض.
- الوحدة الأساسية (`is_base=true`) تصبح وحدة البيع والشراء الافتراضية، ويجب أن يكون
  `factor_to_base=1`، ولا يجوز وجود أكثر من وحدة أساسية أو تكرار `unit_code` أو
  `unit_name_ar` لنفس الدواء.
- الأسعار والمعاملات تُقرأ كنصوص عشرية دقيقة بدون `float`. استخدم النقطة `.` كفاصل
  عشري فقط ولا تستخدم فواصل آلاف أو رموز عملة.
- الباركود يُتحقق منه بقواعد التطبيق (EAN-13/EAN-8/UPC-A مع رقم تحقق صحيح، أو
  كود داخلي رقمي 4–20 خانة، أو Code 128). **نسّق أعمدة `barcode` و`global_code`
  و`unit_code` كـ Text** في Excel حتى لا تُحذف الأصفار البادئة.
- تكرار الباركود داخل الدواء أو بين الأدوية مرفوض.
- `ingredients`: مثال `باراسيتامول 500 mg` أو `باراسيتامول 500 mg; كافيين 65 mg`
  (الفاصل `;` أو سطر جديد أو `|`). كل مادة تحتاج تركيزًا صالحًا حسب محلل التطبيق.
- كل دواء يحتاج `name_ar` و`trade_status` و`manufacturer`، وكل صف يحتاج بيانات
  وحدته كاملة. أسماء الشركات تُوحَّد في كود `MFR-<بصمة>` ثابت؛ حافظ على نفس كتابة
  اسم الشركة.
- **سحب دواء:** لا تحذف صفه من الملف؛ اجعل `trade_status=withdrawn` ليُرسل في
  التحديث التالي. الصفوف المحذوفة من الملف لا تُعتبر سحبًا في وضع delta.
- الملفات غير الصالحة تُرفض برسالة تحدد الصف/العمود والسبب.

---

## 3) بناء اللقطة الكاملة (`snapshot`)

```powershell
.\.venv\Scripts\python.exe owner-tools\catalog_builder\cli.py build `
  --input .\catalog.xlsx --kind snapshot `
  --output .\dist\catalog\packages\catalog-0001.pdcat `
  --manifest .\dist\catalog\manifest.json `
  --key-id catalog-2026
```

- التسلسل الافتراضي `1` (أو `--sequence`). معرّف الحزمة الافتراضي `catalog-0001`
  (أو `--package-id`). وقت الإنشاء UTC الآن (أو `--created-at`).
- يُوقّع الحزمة بـ Ed25519 ويعيد التحقق منها ذاتيًا قبل الكتابة، ثم يكتب `.pdcat`
  بصيغة JSON قانونية مطابقة لعقد `domain/catalog_package.py` (128 حرف hex للتوقيع).
- يُنشئ/يحدّث `manifest.json` تلقائيًا (افتراضيًا بجوار ملف الحزمة) بالحقول:
  `format`, `latest_sequence`, `packages[]` حيث كل عنصر يحتوي `package_id`,
  `sequence`, `key_id`, `sha256`, `size_bytes` (هذا هو اسم الحقل في العقد), `url`.
- رابط الحزمة الافتراضي `/v1/catalog/packages/<اسم الملف>.pdcat`، ويمكن تغييره عبر
  `--url-prefix` أو `--package-url`.
- لإعادة بناء نفس التسلسل عند الاختبار استخدم `--replace-manifest-entry` وإلا
  يُرفض تكرار التسلسل في البيان.

---

## 4) بناء تحديث جزئي (`delta`)

```powershell
.\.venv\Scripts\python.exe owner-tools\catalog_builder\cli.py build `
  --input .\catalog-v2.xlsx --kind delta `
  --base .\dist\catalog\packages\catalog-0001.pdcat `
  --output .\dist\catalog\packages\catalog-0002.pdcat `
  --manifest .\dist\catalog\manifest.json `
  --key-id catalog-2026
```

- يتحقق الأداة من توقيع الحزمة الأساسية (`--base`). إذا كانت موقعة بمفتاح قديم
  مختلف أضف `--base-public-key <64 hex>`. التسلسل الجديد = تسلسل الأساس + 1 تلقائيًا.
- تقارن الأداة كل دواء في الشيت بالنسخة الأساسية وتُضمّن **الأصناف الجديدة
  والمتغيرة فقط** (تغير السعر، حالة التداول، الاسم، الوحدة، الباركود، المواد
  الفعالة...)، مع الشركات المصنعة المشار إليها فقط.
- إذا لم يتغير شيء لا تُكتب حزمة ولا يُعدّل البيان، وتطبع الأداة
  `No changes detected...` وتنتهي بنجاح.
- لا يمكن حذف دواء عبر delta؛ استخدم `trade_status=withdrawn`.

---

## 5) الرفع إلى استضافة ملفات ثابتة

المسارات التي يطلبها التطبيق عند ضبط `CATALOG_SYNC_URL`:

```text
GET {base_url}/v1/catalog/manifest?since=<sequence>
GET {base_url}/v1/catalog/packages/<package_id/file>.pdcat
```

لذلك ارفع الملفات بهذا الشكل (مثال Cloudflare R2 أو GitHub Pages مع `.nojekyll`):

```text
bucket-root/
  v1/catalog/manifest                      <- انسخ manifest.json بهذا الاسم (بدون .json)
  v1/catalog/packages/catalog-0001.pdcat
  v1/catalog/packages/catalog-0002.pdcat
```

على Cloudflare R2: أنشئ Bucket وفعّل الوصول العام (r2.dev أو نطاق مخصص)، ارفع
`manifest.json` كمفتاح `v1/catalog/manifest` (بدون امتداد)، وارفع الحزم تحت
`v1/catalog/packages/`. على GitHub Pages: ضع الملفات بنفس المسارات في الفرع المنشور
وأضف ملف `.nojekyll`؛ إن كان الموقع تحت مسار مشروع مثل `https://user.github.io/repo`
فاضبط `--url-prefix /repo/v1/catalog/packages/` أو `--package-url` بالرابط الكامل،
واستخدم `CATALOG_SYNC_URL=https://user.github.io/repo`.

- في كل مرة ترفع فيها إصدارًا جديدًا ارفع ملف `.pdcat` الجديد ثم `manifest.json`
  المحدّث (البيان يحتوي كل الحزم السابقة والتسلسلات تصاعدية).
- تأكد أن الاستضافة تعمل عبر **HTTPS**؛ عميل المزامنة يرفض الروابط غير الآمنة أو
  التي تشير إلى نطاق مختلف.
- التطبيق يتحقق من توقيع الحزمة بمفتاح `CATALOG_PUBLIC_KEYS` المحلي، ثم من
  `sha256`/`size_bytes`، ثم يعرض المعاينة قبل التطبيق. يمكن أيضًا تسليم ملف `.pdcat`
  يدويًا لاستيراده دون إنترنت.

### الخيارات المفيدة

- `--sheet "اسم الورقة"` لاختيار ورقة عمل في `.xlsx`.
- `--package-url "https://cdn.example.com/catalog-0002.pdcat"` لتحديد رابط صريح.
- `--url-prefix "/catalog/packages/"` لتغيير بادئة الروابط النسبية.
- `--help` لأي أمر لعرض كل الخيارات.

---

## 6) الاختبارات

```powershell
.\.venv\Scripts\python.exe -m pytest tests\unit\test_catalog_builder.py tests\integration\test_catalog_builder_sync.py
```

تغطي الاختبارات: توليد المفاتيح وفصلها عن مفتاح الترخيص، قراءة CSV وXLSX بدقة نصية،
رفض الباركود والأسعار والتكرار غير الصالح، بناء snapshot وdelta، توافق البيان مع
`parse_manifest`، وتطبيق الحزمتين فعليًا عبر `CatalogSyncService` في قاعدة بيانات
اختبارية معزولة.

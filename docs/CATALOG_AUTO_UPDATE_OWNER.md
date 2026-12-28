# التحديث التلقائي لدليل الأدوية عبر GitHub (دليل المالك)

هذا الدليل مختصر للمالك فقط. يقوم ملف العمل
`.github/workflows/catalog-auto-update.yml` مجانًا بما يلي:

- يعمل يوميًا (Cron) أو عند تشغيله يدويًا (`workflow_dispatch`).
- يقرأ قائمة المصادر المرتّبة من `owner-tools/sources.json`:
  - الأساسي: `mahmoudfalous/eg-drugs` (`data/eg_drugs.csv`).
  - الاحتياطي: `karem505/egyptian-drug-database` (`data/egyptian-drugs.csv`).
- يفحص `owner-tools/fetch_and_merge.py` تاريخ آخر تحديث لكل مصدر عبر GitHub API
  (أو `Last-Modified` عند تعذّر الـ API). إن فشل المصدر الأساسي أو كان الاحتياطي
  أحدث منه، ينتقل تلقائيًا إلى المصدر الاحتياطي.
- عند استخدام المصدر الاحتياطي يدمج الأسعار الجديدة ويضيف الأدوية الجديدة دون
  حذف الأسماء أو الوحدات أو الباركودات الصالحة من أحدث حزمة `.pdcat`.
- يفرض **Quality Gate**: يرفض البناء والرفع إذا كان الملف فارغًا أو تالفًا، أو إذا
  انخفض عدد الأدوية بأكثر من 5% مقارنة بأحدث حزمة في `dist/catalog/`.
- يبني حزمة `.pdcat` موقّعة من نوع `delta` مقابل أحدث حزمة في `dist/catalog/`.
- عند وجود تغييرات: يحدّث `dist/catalog/manifest.json` ويرفع الحزمة الجديدة إلى
  المستودع ثم ينشرها على GitHub Pages تلقائيًا.

> **تنبيه أمني:** المفتاح الخاص لا يُكتب أبدًا داخل ملف العمل أو المستودع. يُقرأ فقط
> من GitHub Secret ويُحفظ مؤقتًا في ملف بصلاحيات مقيدة على الـ Runner ثم يُحذف.

---

## 1) إضافة المفتاح الخاص كـ GitHub Secret

1. افتح المستودع على GitHub ثم:
   **Settings → Secrets and variables → Actions → New repository secret**.
2. الاسم بالضبط:

   ```text
   CATALOG_ED25519_PRIVATE_KEY
   ```

3. القيمة: محتوى ملف البذرة الخاصة للكتالوج (64 حرف hex فقط):
   `owner-tools/private-keys/catalog_ed25519_private.key`.
   لا تضع علامات اقتباس أو أسطرًا إضافية.
4. تأكد أن المفتاح الخاص غير مرفوع للمستودع (مجلد `owner-tools/private-keys/`
   مستثنى في `.gitignore`). احتفظ بنسخة احتياطية آمنة منه خارج الجهاز.

## 2) صلاحيات العمل (Workflow)

- **Settings → Actions → General → Workflow permissions**: اختر
  **Read and write permissions** ثم **Save**؛ لأن العمل يرفع تحديث
  `dist/catalog/manifest.json` والحزم الجديدة إلى نفس الفرع.
- إن كان الفرع الرئيسي محميًا (Branch protection) فقد يمنع الـ `GITHUB_TOKEN`
  من الدفع؛ اسمح للـ Actions بالكتابة أو خفف الحماية عن مسار `dist/catalog/`.

## 3) تفعيل GitHub Pages

1. **Settings → Pages → Build and deployment → Source**: اختر
   **GitHub Actions** (وليس Deploy from a branch).
2. شغّل العمل يدويًا أول مرة:
   **Actions → Catalog auto update → Run workflow**.
3. بعد نجاح خطوة **Deploy to GitHub Pages** ستظهر صفحة الموقع. الرابط الأساسي
   يكون عادةً:
   - مشروع عادي: `https://<owner>.github.io/<repo>`
   - موقع المستخدم: `https://<owner>.github.io`
   - أو نطاقًا مخصصًا إن ربطته من إعدادات Pages.

   يكتب العمل تلقائيًا روابط الحزم بالبادئة الصحيحة (`/<repo>/v1/catalog/packages/`
   للمشاريع، أو `/v1/catalog/packages/` لموقع المستخدم/النطاق المخصص).

## 4) تفعيل الرابط العام داخل PharmaDesk

بعد أول نشر ناجح:

1. افتح **الإعدادات → تحديث دليل الأدوية والأسعار**.
2. ضع الرابط الأساسي في **رابط تحديث دليل الأدوية** (الإعداد
   `catalog.online_url`) بدون أي مسار إضافي، مثل:
   `https://<owner>.github.io/<repo>` أو `https://catalog.example.com`.
   (يجب أن يكون HTTPS؛ يمكن بدلًا منه ضبط متغير البيئة `CATALOG_SYNC_URL`).
3. اترك **الفحص التلقائي** مفعّلًا (افتراضي). عند بدء التشغيل بعد تسجيل الدخول
   يفحص البرنامج بهدوء في الخلفية، وإن وجد تحديثًا موقّعًا صالحًا يعرض للمدير
   شريطًا غير مزعج مع زر **معاينة التحديث** لفتح شاشة المعاينة بنقرة واحدة.
4. **التطبيق التلقائي** معطّل افتراضيًا. لا تفعّله إلا إذا أردت تطبيق الحزم
   الموقّعة الصالحة تلقائيًا دون مراجعة؛ عندها قد تتغير أسعار البيع في الدليل.
   حتى مع تفعيله يبقى التحقق من التوقيع والصلاحيات إلزاميًا: لا يُطبّق تلقائيًا
   إلا ما يملك المستخدم صلاحية تطبيقه وصلاحية تغيير الأسعار عند الحاجة، وأي
   تعارض أو نقص صلاحية يترك الحزمة في انتظار المعاينة اليدوية.

## 5) ملاحظات تشغيلية

- لا يعدّل العمل بيانات الإنتاج ولا `.devdata` ولا `demo`؛ فقط ملفات
  `dist/catalog/` داخل المستودع ثم ينشرها على Pages.
- الملفات التي يقرؤها العمل (`owner-tools/catalog_builder/`, `owner-tools/sources.json`,
  `owner-tools/fetch_and_merge.py`, `owner-tools/convert_eg_drugs.py`, `dist/catalog/`)
  يجب أن تكون متتبعة في Git.
- ملف `owner-tools/catalog_eg_v1.csv` والمفاتيح الخاصة مستثناة من Git ولا تُرفع.
- يمكن تجربة التحديث محليًا دون رفع أي شيء عبر:
  `.\.venv\Scripts\python.exe owner-tools\fetch_and_merge.py --output .tmp\catalog_eg_v1.csv`
  (يُرجع رمز خروج غير صفري عند فشل Quality Gate).
- إذا لم تتغير البيانات ولا بادئة الروابط فلن يُنشئ العمل حزمة جديدة ولن يرفع commit.

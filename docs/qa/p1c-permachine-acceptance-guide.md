# P1-C — دليل اختبار قبول التثبيت Per-machine

> **النطاق:** دليل تنفيذي يديره المستخدم بنفسه على Windows تفاعليًا.
> لا يُعدّل هذا الدليل كود التطبيق ولا إعدادات Installer ولا أي قاعدة بيانات.
> الوحدة تحت الاختبار هي النسخة المبنية بالفعل من `PharmaDesk-Setup-0.1.0.exe`.

---

## 0. ثوابت النسخة

```powershell
Get-FileHash "D:\سيستم الصيدليه\.build\installer\PharmaDesk-Setup-0.1.0.exe" -Algorithm SHA256
```

| العنصر | القيمة |
|---|---|
| المسار | `D:\سيستم الصيدليه\.build\installer\PharmaDesk-Setup-0.1.0.exe` |
| الحجم | `153,454,126` بايت |
| SHA-256 | `DC7A1BEBCDAB95ACB768E0B377D8F07647942944697D1D63F67AAD0B2861A93F` |
| الإصدار | `0.1.0` |
| AppId | `{B8E1D6C2-9F4A-4C1D-8A6E-3D5B7C9E1F42}` |
| إعدادات التثبيت | `PrivilegesRequired=admin`, `DefaultDirName={pf}\PharmaDesk`, اختصارات `{commonprograms}` / `{commondesktop}` |

---

## 1. تحضير مساحة الاختبار (داخل المشروع فقط)

```powershell
$project = "D:\سيستم الصيدليه"
$installer = "$project\.build\installer\PharmaDesk-Setup-0.1.0.exe"
$ev = "$project\.tmp\acceptance-evidence"
$testPd = "$project\.tmp\p1c-acceptance\programdata"

New-Item -ItemType Directory -Force -Path $ev | Out-Null
New-Item -ItemType Directory -Force -Path $testPd | Out-Null

"=== INSTALLER ==="
Get-Item $installer | Select-Object FullName, Length
Get-FileHash $installer -Algorithm SHA256
```

كل الأدلة تُحفظ داخل `$ev` فقط. لا تكتب أي دليل داخل `%PROGRAMDATA%` أو `%ProgramFiles%`.

---

## 2. فحص بيانات الإنتاج الحقيقية — تصحيح مهم

> **لا تستخدم** `[Environment]::GetEnvironmentVariable('PROGRAMDATA','Machine')`؛
> قد يُرجع قيمة فارغة على هذا الجهاز، فيفشل `Join-Path`.

### 2.1 في نافذة PowerShell جديدة **غير معاد توجيهها**

```powershell
$realPd = $env:PROGRAMDATA
if (-not $realPd) {
    $realPd = Join-Path $env:SystemDrive 'ProgramData'
}

"=== REAL PRODUCTION DATA ==="
"Real PROGRAMDATA = $realPd"
"Production PharmaDesk exists: $(Test-Path (Join-Path $realPd 'PharmaDesk'))"
Get-ChildItem (Join-Path $realPd 'PharmaDesk') -Recurse -ErrorAction SilentlyContinue |
    Select-Object FullName, Length
```

### 2.2 إذا كانت الجلسة الحالية قد أعادت توجيه `$env:PROGRAMDATA`

لا تستخدم `$env:PROGRAMDATA` لفحص الإنتاج؛ استخدم نافذة PowerShell جديدة، أو:

```powershell
$realPd = Join-Path $env:SystemDrive 'ProgramData'
"Real PROGRAMDATA = $realPd"
"Production PharmaDesk exists: $(Test-Path (Join-Path $realPd 'PharmaDesk'))"
Get-ChildItem (Join-Path $realPd 'PharmaDesk') -Recurse -ErrorAction SilentlyContinue |
    Select-Object FullName, Length
```

### 2.3 قاعدة منع صريحة

- **يُمنع حذف أو تعديل أو نقل أو إعادة تسمية** أي ملف تحت `C:\ProgramData\PharmaDesk`.
- **يُمنع تشغيل التطبيق بالبيئة الافتراضية** إن كان هذا المسار يحتوي بيانات.
- الأوامر في هذا القسم **للقراءة فقط**؛ لا تضف `Remove-Item`, `Move-Item`, `Set-Content`, `icacls /grant` أو ما شابه على هذا المسار.
- إذا وُجدت بيانات حقيقية، استمر في إعادة التوجيه إلى مجلد الاختبار أدناه ولا تلمس المسار الحقيقي.

---

## 3. إعادة توجيه PROGRAMDATA إلى قاعدة الاختبار

في **كل جلسة PowerShell تُشغّل فيها التطبيق**:

```powershell
$env:PROGRAMDATA = "D:\سيستم الصيدليه\.tmp\p1c-acceptance\programdata"
```

ثم شغّل التطبيق من نفس الجلسة:

```powershell
& "$env:ProgramFiles\PharmaDesk\PharmaDesk.exe"
```

> لا تستخدم اختصار Start Menu لتشغيل التطبيق أثناء الاختبار المعزول؛ الاختصار لا يرث متغير الجلسة.
> مصدر الكود: `bootstrap\paths.py::default_production_root()` يقرأ `os.environ["PROGRAMDATA"]`،
> وكل المسارات (DB/slogs/backups/tmp/cache/ACL marker) مشتقة منه عبر `WorkspacePaths.production()`.

---

## 4. إنشاء حساب Standard User بأمان

من حساب إداري، تحقق أولًا من عدم وجوده:

```powershell
if (Get-LocalUser -Name P1CTester -ErrorAction SilentlyContinue) {
    throw "الحساب موجود بالفعل؛ لا تعد إنشائه"
}
$pwd = Read-Host "كلمة مرور مؤقتة للحساب" -AsSecureString
New-LocalUser -Name P1CTester -Password $pwd -PasswordNeverExpires:$false -AccountExpires (Get-Date).AddDays(2)
```

لا تكتب كلمة مرور ثابتة في هذا الدليل ولا في أمر محفوظ بسجل PowerShell.

تأكد من العضوية:

```powershell
Get-LocalGroupMember -Group Users | Where-Object Name -like "*P1CTester*"
Get-LocalGroupMember -Group Administrators | Where-Object Name -like "*P1CTester*"
```

**مطلوب:** عضو في `Users` وليس في `Administrators`. ثم **سجّل الخروج وسجّل الدخول فعليًا كـ`P1CTester`**. `runas` من حساب إداري لا يُعد اختبارًا.

داخل جلسة `P1CTester`:

```powershell
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$p  = New-Object Security.Principal.WindowsPrincipal($id)
"User=$($id.Name)  IsAdmin=$($p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator))"
whoami /groups | Select-String "S-1-5-32-544|S-1-16-"
```

**Pass:** `IsAdmin=False` وغياب SID `S-1-5-32-544`.

---

## 5. خطوات الاختبار

### A. التثبيت مع UAC
انقر مرتين على المثبّت، وافق على UAC ببيانات إدارية، وأكمل المعالج. احفظ صورة UAC في `$ev`.

```powershell
Test-Path "$env:ProgramFiles\PharmaDesk\PharmaDesk.exe"
(Get-Item "$env:ProgramFiles\PharmaDesk\PharmaDesk.exe").VersionInfo | Select ProductName,ProductVersion
```

### B. مسار التطبيق واختصارات جميع المستخدمين

```powershell
Get-ChildItem "$env:ProgramFiles\PharmaDesk" | Select Name
Test-Path "$env:PROGRAMDATA\Microsoft\Windows\Start Menu\Programs\PharmaDesk\PharmaDesk.lnk"
Test-Path "C:\Users\Public\Desktop\PharmaDesk.lnk"
Get-ItemProperty "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*" |
    Where-Object DisplayName -eq "PharmaDesk"
```

### C. أول تشغيل بحساب Standard User
في جلسة `P1CTester` وبعد ضبط `$env:PROGRAMDATA`، شغّل EXE من PowerShell. أنشئ المدير الأول ببيانات اختبار ثم سجّل الدخول.

```powershell
Get-ChildItem "$env:PROGRAMDATA\PharmaDesk" -Recurse -File | Select FullName,Length
Get-Process PharmaDesk | Select Id,Path
```

**Pass:** `data\pharmadesk.db` و`logs\pharmadesk.log` و`.acl-v2` تحت مسار الاختبار، و`IsAdmin=False`.

### D. RTL وقراءة/كتابة آمنة
أنشئ تصنيفًا ومنتجًا بالباركود `6221000000010`، وموردًا، وفاتورة شراء بتشغيلة صلاحيتها `2035-01-01`، ثم نفّذ بيعًا نقديًا وراجع التقارير. تجنّب زر «حفظ PDF» (يحفظ في Documents بطلب المستخدم).

```powershell
$db = "$env:PROGRAMDATA\PharmaDesk\data\pharmadesk.db"
& "D:\سيستم الصيدليه\.venv\Scripts\python.exe" -c "import sqlite3,sys; c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True); print('users',c.execute('select count(*) from users').fetchone()[0]); print('sales',c.execute('select count(*) from sales').fetchone()[0]); print('integrity',c.execute('pragma integrity_check').fetchone()[0])" $db
Get-Content "$env:PROGRAMDATA\PharmaDesk\logs\pharmadesk.log" -Tail 20
```

### E. عدم الكتابة داخل Program Files

```powershell
$app = "$env:ProgramFiles\PharmaDesk"
Get-ChildItem $app -Recurse -File | ForEach-Object {
    "{0}|{1}|{2}" -f $_.FullName.Substring($app.Length),$_.Length,(Get-FileHash $_.FullName -Algorithm SHA256).Hash
} | Sort-Object | Set-Content "$ev\pf-before.txt"

# شغّل التطبيق، نفّذ بيعًا، ثم أغلقه

Get-ChildItem $app -Recurse -File | ForEach-Object {
    "{0}|{1}|{2}" -f $_.FullName.Substring($app.Length),$_.Length,(Get-FileHash $_.FullName -Algorithm SHA256).Hash
} | Sort-Object | Set-Content "$ev\pf-after.txt"
Compare-Object (Get-Content "$ev\pf-before.txt") (Get-Content "$ev\pf-after.txt")
Get-ChildItem $app -Recurse -File -Include *.db,*.db-wal,*.db-shm,*.log
```

**Pass:** `Compare-Object` فارغ، ولا ملفات `.db/.log` داخل Program Files.

### F. نسخة احتياطية قبل الإزالة (شرط الاختبار)
من واجهة التطبيق: صفحة «النسخ الاحتياطي» → أنشئ نسخة اختبار.

```powershell
$bdir = "$env:PROGRAMDATA\PharmaDesk\backups"
Get-ChildItem $bdir -Filter *.pdbk.zip | Get-FileHash -Algorithm SHA256 |
    Select-Object Path,Hash | Set-Content "$ev\backups-before.txt"
```

- وُجدت نسخة → سجّل البصمة وأكمل اختبار الإزالة.
- لم توجد → اختبار الاحتفاظ بالنسخ = `Not Tested`.

### G. إعادة تثبيت **نفس الإصدار 0.1.0** — ليست ترقية
شغّل نفس المثبّت مرة ثانية (UAC). **لا تفترض وجود صفحة Repair/Reinstall**؛ Inno Setup لا يوفر صفحة maintenance مدمجة، بل يعيد تثبيت الملفات فوق الموجودة بنفس `AppId` ويُحدِّث نفس سجل الإزالة.

```powershell
(Get-FileHash "$env:PROGRAMDATA\PharmaDesk\data\pharmadesk.db" -Algorithm SHA256).Hash
& "D:\سيستم الصيدليه\.venv\Scripts\python.exe" -c "import sqlite3,sys; c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True); print('sales',c.execute('select count(*) from sales').fetchone()[0])" "$env:PROGRAMDATA\PharmaDesk\data\pharmadesk.db"
```

**Pass:** التطبيق يعمل، عدد المبيعات لم ينقص، ولا تظهر شاشة أول تشغيل.
**تنبيه:** هذا **reinstall لنفس الإصدار**، وليس ترقية إلى إصدار أحدث.

### H. الإزالة مع بقاء البيانات والنسخ

```powershell
& "$env:ProgramFiles\PharmaDesk\unins000.exe"   # مع UAC
Test-Path "$env:ProgramFiles\PharmaDesk\PharmaDesk.exe"
Test-Path "$env:PROGRAMDATA\Microsoft\Windows\Start Menu\Programs\PharmaDesk\PharmaDesk.lnk"
Test-Path "$env:PROGRAMDATA\PharmaDesk\data\pharmadesk.db"
Get-ChildItem "$env:PROGRAMDATA\PharmaDesk\backups" -Filter *.pdbk.zip | Get-FileHash -Algorithm SHA256 | Select Path,Hash
Get-ItemProperty "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*" | Where-Object DisplayName -eq "PharmaDesk"
```

**Pass:** ملفات التطبيق والاختصار ومفتاح HKLM اختفت؛ DB موجود؛ بصمات النسخ مطابقة لما في `backups-before.txt`. لا تحذف مجلد البيانات.

### I. إعادة التثبيت بعد الإزالة
شغّل المثبّت ثالثة (UAC)، ثم من جلسة `P1CTester` اضبط `$env:PROGRAMDATA` وسجّل الدخول بـ`accept_admin`.

```powershell
& "D:\سيستم الصيدليه\.venv\Scripts\python.exe" -c "import sqlite3,sys; c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True); print('users',c.execute('select count(*) from users').fetchone()[0]); print('sales',c.execute('select count(*) from sales').fetchone()[0]); print('integrity',c.execute('pragma integrity_check').fetchone()[0])" "$env:PROGRAMDATA\PharmaDesk\data\pharmadesk.db"
```

**Pass:** لا تظهر شاشة إنشاء المدير، وتُستعاد البيانات السابقة.

---

## 6. التراجع الآمن

1. أزِل التطبيق عبر `unins000.exe` أو الإعدادات.
2. **لا تحذف `%PROGRAMDATA%\PharmaDesk` الحقيقي ولا تعدّله.** لا تغيّر ACL.
3. إن كان مجلد الاختبار الذي أنشأته تحت المشروع فقط ولا تريد الاحتفاظ به:
   ```powershell
   Remove-Item "D:\سيستم الصيدليه\.tmp\p1c-acceptance\programdata" -Recurse -Force
   ```
   احتفظ بـ `.tmp\acceptance-evidence`.
4. احذف حساب الاختبار من جلسة إدارية:
   ```powershell
   Remove-LocalUser -Name P1CTester
   ```
5. لا تُنفَّذ Migration ولا تُغيَّر OD-05.

---

## 7. جدول Pass / Fail / Not Tested

| # | الاختبار | Pass/Fail/Not Tested | الدليل |
|---:|---|---|---|
| 1 | UAC عند التثبيت |  | صورة + نجاح التثبيت |
| 2 | تثبيت في `%ProgramFiles%\PharmaDesk` |  | `Test-Path` + VersionInfo |
| 3 | اختصارات كل المستخدمين |  | Start Menu عام + HKLM |
| 4 | Standard User مؤكد |  | `IsAdmin=False` + `whoami /groups` |
| 5 | فحص `C:\ProgramData\PharmaDesk` دون تعديل |  | ناتج القسم 2 + لا أوامر كتابة |
| 6 | أول تشغيل وقاعدة اختبار |  | DB + log + `.acl-v2` في مسار الاختبار |
| 7 | RTL + قراءة/كتابة |  | `users`,`sales`,`integrity=ok` |
| 8 | لا كتابة في Program Files |  | `Compare-Object` فارغ |
| 9 | نسخة احتياطية قبل الإزالة |  | بصمة في `backups-before.txt` |
| 10 | إعادة تثبيت **0.1.0** مع بقاء البيانات |  | عدد المبيعات لم ينقص |
| 11 | الإزالة مع بقاء DB والنسخ |  | بصمات مطابقة + غياب ملفات التطبيق |
| 12 | إعادة التثبيت واستعادة البيانات |  | لا first-run + نفس البيانات |
| 13 | ترقية لإصدار أحدث | Not Tested (متوقع) | لا يوجد installer أحدث |
| 14 | Clean Windows VM | Not Tested (متوقع) | غير متاح |
| 15 | ACL/OD-05 لم يتغيرا |  | `icacls` للقراءة فقط |

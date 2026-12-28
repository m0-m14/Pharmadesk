"""Permission catalogue and role defaults.

Authorization is enforced in the service layer; the UI only hides controls as a
cosmetic convenience.  ``deny by default`` is implemented by checking an explicit
permission for every mutating use case.
"""

from __future__ import annotations

from dataclasses import dataclass

SALES_CREATE = "sales.create"
SALES_READ = "sales.read"
SALES_CREDIT = "sales.credit"
SALES_DISCOUNT = "sales.discount"
SALES_PRICE_OVERRIDE = "sales.price_override"
SALES_VOID = "sales.void"
SALES_RETURN = "sales.return"
SALES_RETURN_REVERSE = "sales.return.reverse"
SALES_REPRINT = "sales.reprint"
INVENTORY_ADJUST = "inventory.adjust"
INVENTORY_WRITEOFF = "inventory.writeoff"
INVENTORY_NEGATIVE_OVERRIDE = "inventory.negative_override"
INVENTORY_RESTOCK_AFTER_INSPECTION = "inventory.restock_after_inspection"
INVENTORY_STOCKTAKE = "inventory.stocktake"
INVENTORY_STOCKTAKE_POST = "inventory.stocktake.post"
INVENTORY_STOCKTAKE_CANCEL = "inventory.stocktake.cancel"
PURCHASES_POST = "purchases.post"
PURCHASES_RETURN = "purchases.return"
PURCHASES_RETURN_REVERSE = "purchases.return.reverse"
PURCHASES_READ = "purchases.read"
SUPPLIER_PAYMENT_CREATE = "suppliers.payment.create"
SUPPLIER_PAYMENT_REVERSE = "suppliers.payment.reverse"
SUPPLIER_STATEMENT_EXPORT = "suppliers.statement.export"
INVENTORY_READ = "inventory.read"
CASH_READ = "cash.read"
CATALOGUE_EDIT = "catalogue.edit"
CATALOGUE_READ = "catalogue.read"
CATALOGUE_PRICE_CHANGE = "catalogue.price_change"
CATALOGUE_SYNC_VIEW = "catalogue.sync.view"
CATALOGUE_SYNC_APPLY = "catalogue.sync.apply"
CUSTOMERS_EDIT = "customers.edit"
CUSTOMERS_READ = "customers.read"
CUSTOMERS_CREDIT_LIMIT = "customers.credit_limit"
CREDIT_COLLECT = "credit.collect"
CREDIT_ALLOCATE_MANUAL = "credit.allocate_manual"
CREDIT_WRITEOFF = "credit.writeoff"
IMPORT_COMMIT = "import.commit"
REPORTS_VIEW = "reports.view"
REPORTS_COST = "reports.cost"
CASH_EXPENSE = "cash.expense"
CASH_MOVEMENT = "cash.movement"
SHIFT_OPEN = "shift.open"
SHIFT_CLOSE = "shift.close"
ADMIN_USERS = "admin.users"
ADMIN_BACKUP = "admin.backup"
ADMIN_RESTORE = "admin.restore"
ADMIN_SETTINGS = "admin.settings"
ADMIN_AUDIT = "admin.audit"

PERMISSION_LABELS: dict[str, str] = {
    SALES_CREATE: "إنشاء فاتورة بيع",
    SALES_READ: "عرض الفواتير",
    SALES_CREDIT: "بيع آجل",
    SALES_DISCOUNT: "خصم على الفاتورة أو البند",
    SALES_PRICE_OVERRIDE: "تعديل سعر البيع",
    SALES_VOID: "إلغاء فاتورة بيع",
    SALES_RETURN: "مرتجع بيع",
    SALES_RETURN_REVERSE: "عكس مرتجع بيع",
    SALES_REPRINT: "إعادة طباعة إيصال",
    INVENTORY_ADJUST: "تسوية مخزون",
    INVENTORY_WRITEOFF: "إعدام مخزون",
    INVENTORY_NEGATIVE_OVERRIDE: "تجاوز الرصيد السالب",
    INVENTORY_RESTOCK_AFTER_INSPECTION: "إعادة مرتجع للمخزون بعد فحص موثق",
    INVENTORY_STOCKTAKE: "إنشاء جلسة جرد وعدّ الأصناف",
    INVENTORY_STOCKTAKE_POST: "مراجعة واعتماد وترحيل فروق الجرد",
    INVENTORY_STOCKTAKE_CANCEL: "إلغاء جلسة جرد قبل الترحيل",
    PURCHASES_POST: "ترحيل فاتورة شراء",
    PURCHASES_RETURN: "مرتجع شراء",
    PURCHASES_RETURN_REVERSE: "عكس مرتجع شراء",
    PURCHASES_READ: "عرض فواتير الشراء والموردين",
    SUPPLIER_PAYMENT_CREATE: "تسجيل دفعة مورد",
    SUPPLIER_PAYMENT_REVERSE: "عكس دفعة مورد",
    SUPPLIER_STATEMENT_EXPORT: "تصدير كشف حساب مورد",
    INVENTORY_READ: "عرض المخزون والتشغيلات",
    CASH_READ: "عرض حركة الخزينة والمصروفات",
    CATALOGUE_EDIT: "إضافة وتعديل الأصناف",
    CATALOGUE_READ: "عرض الأصناف والبحث",
    CATALOGUE_PRICE_CHANGE: "تغيير أسعار البيع",
    CATALOGUE_SYNC_VIEW: "عرض مزامنة دليل الأدوية",
    CATALOGUE_SYNC_APPLY: "تطبيق حزم مزامنة دليل الأدوية",
    CUSTOMERS_EDIT: "إدارة العملاء",
    CUSTOMERS_READ: "عرض العملاء وكشوف الحساب",
    CUSTOMERS_CREDIT_LIMIT: "تحديد وتجاوز حد الائتمان",
    CREDIT_COLLECT: "تحصيل مديونية",
    CREDIT_ALLOCATE_MANUAL: "توزيع دفعة يدويًا",
    CREDIT_WRITEOFF: "إعدام مديونية",
    IMPORT_COMMIT: "تنفيذ استيراد الأصناف",
    REPORTS_VIEW: "عرض التقارير",
    REPORTS_COST: "عرض تقارير التكلفة والأرباح",
    CASH_EXPENSE: "تسجيل مصروف",
    CASH_MOVEMENT: "إيداع وسحب نقدية",
    SHIFT_OPEN: "فتح وردية",
    SHIFT_CLOSE: "إغلاق وردية",
    ADMIN_USERS: "إدارة المستخدمين",
    ADMIN_BACKUP: "إنشاء نسخة احتياطية",
    ADMIN_RESTORE: "استعادة نسخة احتياطية",
    ADMIN_SETTINGS: "إعدادات النظام",
    ADMIN_AUDIT: "عرض سجل التدقيق",
}

ROLE_LABELS: dict[str, str] = {
    "ADMIN": "مدير النظام",
    "PHARMACIST": "صيدلي",
    "CASHIER": "كاشير",
    "STOREKEEPER": "أمين مخزن",
    "ACCOUNTANT": "محاسب",
}

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "ADMIN": frozenset(PERMISSION_LABELS),
    "PHARMACIST": frozenset(
        {
            SALES_CREATE,
            SALES_READ,
            SALES_CREDIT,
            SALES_DISCOUNT,
            SALES_PRICE_OVERRIDE,
            SALES_VOID,
            SALES_RETURN,
            SALES_REPRINT,
            INVENTORY_ADJUST,
            INVENTORY_WRITEOFF,
            INVENTORY_NEGATIVE_OVERRIDE,
            INVENTORY_RESTOCK_AFTER_INSPECTION,
            INVENTORY_STOCKTAKE,
            INVENTORY_STOCKTAKE_POST,
            INVENTORY_STOCKTAKE_CANCEL,
            INVENTORY_READ,
            PURCHASES_POST,
            PURCHASES_RETURN,
            PURCHASES_READ,
            SUPPLIER_PAYMENT_CREATE,
            SUPPLIER_STATEMENT_EXPORT,
            CATALOGUE_EDIT,
            CATALOGUE_READ,
            CATALOGUE_PRICE_CHANGE,
            CATALOGUE_SYNC_VIEW,
            CUSTOMERS_EDIT,
            CUSTOMERS_READ,
            CUSTOMERS_CREDIT_LIMIT,
            CREDIT_COLLECT,
            CREDIT_ALLOCATE_MANUAL,
            REPORTS_VIEW,
            REPORTS_COST,
            CASH_EXPENSE,
            CASH_MOVEMENT,
            CASH_READ,
            SHIFT_OPEN,
            SHIFT_CLOSE,
            IMPORT_COMMIT,
        }
    ),
    "CASHIER": frozenset(
        {
            SALES_CREATE,
            SALES_READ,
            SALES_CREDIT,
            SALES_DISCOUNT,
            SALES_REPRINT,
            CREDIT_COLLECT,
            REPORTS_VIEW,
            CATALOGUE_READ,
            INVENTORY_READ,
            CUSTOMERS_READ,
            CASH_READ,
            SHIFT_OPEN,
            SHIFT_CLOSE,
        }
    ),
    "STOREKEEPER": frozenset(
        {
            INVENTORY_ADJUST,
            INVENTORY_WRITEOFF,
            INVENTORY_RESTOCK_AFTER_INSPECTION,
            INVENTORY_STOCKTAKE,
            INVENTORY_READ,
            PURCHASES_POST,
            PURCHASES_RETURN,
            PURCHASES_READ,
            CATALOGUE_EDIT,
            CATALOGUE_READ,
            CATALOGUE_PRICE_CHANGE,
            IMPORT_COMMIT,
            REPORTS_VIEW,
            CASH_READ,
            SHIFT_OPEN,
        }
    ),
    "ACCOUNTANT": frozenset(
        {
            CREDIT_COLLECT,
            CREDIT_ALLOCATE_MANUAL,
            REPORTS_VIEW,
            REPORTS_COST,
            CASH_EXPENSE,
            ADMIN_AUDIT,
            SALES_READ,
            CUSTOMERS_READ,
            CATALOGUE_READ,
            INVENTORY_READ,
            PURCHASES_READ,
            CASH_READ,
            SHIFT_CLOSE,
            SUPPLIER_PAYMENT_CREATE,
            SUPPLIER_STATEMENT_EXPORT,
        }
    ),
}


@dataclass(frozen=True, slots=True)
class Actor:
    """The authenticated principal passed to every use case."""

    user_id: int
    username: str
    full_name: str
    role_code: str
    permissions: frozenset[str]
    must_change_password: bool = False

    def can(self, permission: str) -> bool:
        return permission in self.permissions


class PermissionDeniedError(Exception):
    """The actor does not hold the required permission."""

    def __init__(self, permission: str) -> None:
        self.permission = permission
        super().__init__(f"لا تملك صلاحية تنفيذ هذه العملية ({permission}).")


class PasswordChangeRequiredError(Exception):
    """The account is still on a temporary password."""

    def __init__(self) -> None:
        super().__init__("يجب تغيير كلمة المرور المؤقتة قبل استخدام النظام.")


def require(actor: Actor, permission: str) -> None:
    if actor.must_change_password:
        raise PasswordChangeRequiredError()
    if not actor.can(permission):
        raise PermissionDeniedError(permission)


def require_any(actor: Actor, permissions: frozenset[str] | tuple[str, ...]) -> None:
    if actor.must_change_password:
        raise PasswordChangeRequiredError()
    if not any(actor.can(permission) for permission in permissions):
        raise PermissionDeniedError(" | ".join(sorted(permissions)))

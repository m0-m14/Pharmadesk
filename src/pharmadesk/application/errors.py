"""Application-level errors with Arabic user-facing messages."""

from __future__ import annotations


class AppError(Exception):
    """Base error that may be shown directly to the user."""

    code = "app_error"

    def __init__(self, message_ar: str, *, code: str | None = None) -> None:
        self.message_ar = message_ar
        if code is not None:
            self.code = code
        super().__init__(message_ar)


class ValidationError(AppError):
    code = "validation"


class NotFoundError(AppError):
    code = "not_found"


class ConflictError(AppError):
    code = "conflict"


class AuthenticationError(AppError):
    code = "auth"


class ClockIntegrityError(AppError):
    code = "clock"


class StockFailure(AppError):
    code = "stock"


class ShiftRequiredError(AppError):
    code = "shift_required"


class BusyDatabaseError(AppError):
    """The database write lock could not be acquired within the retry budget."""

    code = "database_busy"

    def __init__(self) -> None:
        super().__init__(
            "قاعدة البيانات مشغولة بعملية أخرى الآن. لم تُنفَّذ العملية ولم يُسجَّل أي تغيير. "
            "انتظر لحظة ثم أعد المحاولة."
        )

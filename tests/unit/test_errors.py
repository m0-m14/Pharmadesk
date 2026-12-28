from __future__ import annotations

import pytest

from pharmadesk.domain import (
    DomainError,
    InvalidDocumentUidError,
    InvalidNumberError,
    InvalidValueTypeError,
    NonFiniteValueError,
    PrecisionError,
    ValueOutOfRangeError,
)

DOMAIN_ERRORS = (
    InvalidDocumentUidError,
    InvalidNumberError,
    InvalidValueTypeError,
    NonFiniteValueError,
    PrecisionError,
    ValueOutOfRangeError,
)


def test_all_domain_errors_share_the_base_class() -> None:
    for error_type in DOMAIN_ERRORS:
        assert issubclass(error_type, DomainError)


def test_errors_keep_standard_exception_contracts() -> None:
    assert issubclass(InvalidValueTypeError, TypeError)
    for error_type in (
        InvalidDocumentUidError,
        InvalidNumberError,
        NonFiniteValueError,
        PrecisionError,
        ValueOutOfRangeError,
    ):
        assert issubclass(error_type, ValueError)


def test_domain_error_can_be_raised_and_caught() -> None:
    with pytest.raises(DomainError, match="example"):
        raise DomainError("example")

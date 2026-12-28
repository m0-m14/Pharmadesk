"""Domain-level errors shared by value objects and future domain services."""

from __future__ import annotations


class DomainError(Exception):
    """Base class for errors raised by the domain layer."""


class InvalidValueTypeError(DomainError, TypeError):
    """Raised when a value has a type forbidden by the domain (notably float)."""


class InvalidNumberError(DomainError, ValueError):
    """Raised when a text value cannot be parsed as a decimal."""


class NonFiniteValueError(DomainError, ValueError):
    """Raised for NaN or infinite decimal values."""


class PrecisionError(DomainError, ValueError):
    """Raised when a value has more decimal places than the value object allows."""


class ValueOutOfRangeError(DomainError, ValueError):
    """Raised when a value cannot be represented by the storage range."""


class InvalidDocumentUidError(DomainError, ValueError):
    """Raised when a document identifier is not a valid ULID."""

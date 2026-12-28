"""Errors raised by the owner catalogue builder."""

from __future__ import annotations


class CatalogBuilderError(ValueError):
    """Invalid spreadsheet, key, base package or build configuration."""

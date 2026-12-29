"""Errors raised by the owner application-update builder."""

from __future__ import annotations


class UpdateBuilderError(ValueError):
    """Invalid source folder, key, manifest or build configuration."""

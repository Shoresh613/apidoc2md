"""Expose the Settings model and accessor for configuration-heavy modules."""

from .settings import Settings, get_settings

__all__ = ["Settings", "get_settings"]

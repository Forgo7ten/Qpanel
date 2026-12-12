"""Core utilities and lazy DI container export (prevents circular imports)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .container import AppContainer

__all__ = ["AppContainer"]


def __getattr__(name: str):
    if name == "AppContainer":
        from .container import AppContainer

        return AppContainer
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

"""Stand-in for a database driver that is not installed: the plugin module still imports, and using the driver raises
a clear "install <package>" error."""

from __future__ import annotations

from typing import Any


class _MissingDriverMeta(type):
    def __getattr__(cls, attr: str) -> Any:
        if attr.startswith("__"):
            raise AttributeError(attr)
        raise ImportError(cls._message)  # type: ignore[attr-defined]

    def __instancecheck__(cls, obj: Any) -> bool:
        raise ImportError(cls._message)  # type: ignore[attr-defined]


def missing_driver(name: str, package: str) -> Any:
    """A placeholder named ``name`` for a driver of the pip package ``package``."""
    return _MissingDriverMeta(name, (), {"_message": f"The {package} package is not installed: pip install {package}"})

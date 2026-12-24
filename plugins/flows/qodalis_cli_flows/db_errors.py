"""What the databases' drivers raise for the two failures a store handles itself."""

from __future__ import annotations

from typing import Any

__all__ = ["is_deadlock", "is_unique_violation"]


def _codes(err: BaseException) -> list[str]:
    out = [str(getattr(err, name, "")) for name in ("sqlstate", "pgcode", "code", "errno", "number")]
    args = getattr(err, "args", ())
    if args and isinstance(args[0], int):
        out.append(str(args[0]))
    return out


def is_deadlock(err: Any) -> bool:
    """A deadlock or serialization failure: the database rolled the transaction back and it may be run again."""
    if not isinstance(err, BaseException):
        return False
    return any(code in ("40P01", "40001", "1213", "1205") for code in _codes(err))


def is_unique_violation(err: Any) -> bool:
    """True for the error a database raises when a unique or primary key is violated (PostgreSQL, MySQL, SQL Server, SQLite)."""
    if not isinstance(err, BaseException):
        return False
    codes = _codes(err)
    if any(code in ("23505", "1062", "2627", "2601") for code in codes):
        return True
    text = str(err).lower()
    name = type(err).__name__
    if name == "IntegrityError" and ("unique" in text or "primary key" in text or "duplicate" in text):
        return True  # SQLite: "UNIQUE constraint failed: ..."
    return "unique violation" in text or "duplicate key" in text or "duplicate entry" in text

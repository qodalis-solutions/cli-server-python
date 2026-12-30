"""Database errors the API answers as a 409 instead of a 500."""

from __future__ import annotations

from typing import Any


def _codes(err: Any) -> list[str]:
    out = [str(getattr(err, "sqlstate", "") or ""), str(getattr(err, "pgcode", "") or ""), str(getattr(err, "sqlite_errorname", "") or "")]
    for a in getattr(err, "args", ()) or ():
        if isinstance(a, int):
            out.append(str(a))
    cause = getattr(err, "__cause__", None)
    if cause is not None and cause is not err:
        out.extend(_codes(cause))
    return out


def is_deadlock(err: Any) -> bool:
    """A deadlock or serialization failure: the database rolled the transaction back and it may be run again."""
    codes = _codes(err)
    return any(c in ("40P01", "40001", "1213", "1205") for c in codes)


def is_unique_violation(err: Any) -> bool:
    """The error a database raises when a unique or primary key is violated (PostgreSQL, MySQL, SQL Server, SQLite)."""
    codes = _codes(err)
    if any(c in ("23505", "1062", "2627", "2601") or c.startswith("SQLITE_CONSTRAINT_UNIQUE") or c.startswith("SQLITE_CONSTRAINT_PRIMARYKEY") for c in codes):
        return True
    import sqlite3

    if isinstance(err, sqlite3.IntegrityError) and ("UNIQUE" in str(err) or "PRIMARY KEY" in str(err)):
        return True
    name = type(err).__name__
    return name in ("UniqueViolationError", "UniqueViolation") or (name == "IntegrityError" and "duplicate" in str(err).lower())

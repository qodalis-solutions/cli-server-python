"""The HMAC key of signed download links when ``linkSecret`` is not configured: kept in the plugin's state directory (memory store)
or in the shared reports store under :data:`LINK_SECRET_KEY` (database store), so an API and a worker agree on it."""

from __future__ import annotations

import os
import secrets
from typing import Optional

#: The key of the shared secret in the reports store's settings table.
LINK_SECRET_KEY = "reports.linkSecret"


def read_secret_file(directory: str) -> Optional[str]:
    """The secret an older version kept in ``<directory>/link-secret``, or None."""
    try:
        with open(os.path.join(directory, "link-secret"), encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def stored_secret(directory: str) -> str:
    """The HMAC key kept in the plugin's own data directory (generated once)."""
    path = os.path.join(directory, "link-secret")
    try:
        existing = read_secret_file(directory)
        if existing:
            return existing
        os.makedirs(directory, exist_ok=True)
        value = secrets.token_hex(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(value)
        return value
    except OSError:
        return secrets.token_hex(32)

"""After the upgrade no 3.0.0 session or ``qcli_pat_`` token is accepted.  Python's users plugin keeps sessions and API tokens in memory only (no SQL
or file store exists, and the 3.0.0 database holds no table for them), so a restart already ends every one of them; the new prefix is ``qd_pat_``."""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from fastapi.testclient import TestClient

import qodalis_server_users.stores as stores
from qodalis_server_users.stores import interfaces

from .test_api_tokens import BASE, _h, _make

ROOT = Path(__file__).resolve().parent.parent


def test_every_store_of_sessions_and_api_tokens_is_in_memory():
    implementations = [
        name for name, cls in inspect.getmembers(stores, inspect.isclass)
        if any(issubclass(cls, i) and cls is not i for i in (interfaces.ISessionStore, interfaces.IApiTokenStore))
    ]
    assert implementations and all(n.startswith("InMemory") for n in implementations), implementations


def test_the_3_0_0_database_holds_no_sessions_or_tokens():
    dump = (ROOT / "tests" / "fixtures" / "upgrade" / "sqlite-3.0.0.sql").read_text(encoding="utf-8")
    assert not re.search(r'CREATE TABLE[^\n]*"Qcli\w*(Session|ApiToken|Token)', dump)


def test_a_3_0_0_session_or_qcli_pat_token_is_rejected():
    result, _ = _make()
    with TestClient(result.app) as client:
        for token in ("qcli_pat_" + "A" * 43, "a-session-token-of-3.0.0"):
            assert client.get(BASE + "/tokens", headers=_h(token)).status_code == 401, token

"""``guarded_fetch`` names the extra it needs; ``server:restarting`` is declared."""

import sys

import pytest

from qodalis_cli_server_abstractions.guarded_http import guarded_fetch


async def test_guarded_fetch_without_httpx_names_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "httpx", None)
    with pytest.raises(ImportError, match=r"qodalis-cli-server-abstractions\[http\]"):
        await guarded_fetch("https://example.com/")


def test_server_restarting_is_declared_for_admin_access():
    from qodalis_cli.events.core_declarations import CORE_EVENT_DECLARATIONS as declarations

    by_name = {d.type: d for d in declarations}
    assert by_name["server:restarting"].audience == {"permission": "admin:access"}

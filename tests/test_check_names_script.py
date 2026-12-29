"""The names check allows lines, not whole runtime files: a new leak in a file that holds old names on purpose still fails."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_names", ROOT / "scripts" / "check-names.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

ENTRIES = check.parse_allow((ROOT / "scripts" / "check-names.allow").read_text(encoding="utf-8"))
RUNTIME = [
    "plugins/databases/qodalis_server_databases/runner.py", "plugins/databases/qodalis_server_databases/sources.py",
    "plugins/events-database/qodalis_server_events_database/transport.py", "packages/abstractions/src/qodalis_server_abstractions/config/config_store.py",
    "packages/abstractions/src/qodalis_server_abstractions/table_names.py", "src/qodalis_server/server_plugins/qd_server_plugins.py", "README.md",
]


def test_no_runtime_file_is_allowed_as_a_whole():
    for path in RUNTIME:
        assert not check.allowed(path, ENTRIES), path


def test_a_line_that_is_not_one_of_the_listed_old_names_fails():
    for path in RUNTIME:
        assert not check.allowed(path, ENTRIES, 'headers = {"X-Client": "qcli-new-leak"}'), path


def test_the_listed_line_passes():
    assert check.allowed("plugins/databases/qodalis_server_databases/runner.py", ENTRIES, "the ``Qcli<Base>`` tables")
    assert check.allowed("src/qodalis_server/upgrade/qd_upgrade.py", ENTRIES, "anything: the upgrade folder is allowed whole")

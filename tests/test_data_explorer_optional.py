"""The data explorer is optional: the core server imports and starts, with its MCP endpoint and the Console routes, when none of the
``qodalis_server_data_explorer*`` packages can be imported."""

from __future__ import annotations

import subprocess
import sys
import textwrap

SCRIPT = textwrap.dedent(
    """
    import importlib.abc, sys

    class Blocker(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name.startswith("qodalis_server_data_explorer"):
                raise ModuleNotFoundError(f"blocked: {name}", name=name)
            return None

    sys.meta_path.insert(0, Blocker())

    from fastapi.testclient import TestClient
    from qodalis_server import QdServerOptions, create_qd_server

    server = create_qd_server(QdServerOptions(mcp=True))
    client = TestClient(server.app)
    assert client.get("/api/v1/qd/version").status_code == 200
    assert client.get("/api/v1/qd/commands").status_code == 200
    assert not any(name.startswith("qodalis_server_data_explorer") for name in sys.modules)
    print("ok")
    """
)


def test_the_core_server_starts_without_the_data_explorer_packages() -> None:
    result = subprocess.run([sys.executable, "-c", SCRIPT], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().endswith("ok")

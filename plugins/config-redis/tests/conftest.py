from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(__file__)
# The plugin source, the server, the abstractions, and the repository root (the shared store contract in tests/)
for path in (
    os.path.join(_HERE, ".."),
    os.path.join(_HERE, "..", "..", "..", "src"),
    os.path.join(_HERE, "..", "..", "..", "packages", "abstractions", "src"),
    os.path.join(_HERE, "..", "..", ".."),
):
    sys.path.insert(0, os.path.abspath(path))

# Starlette's TestClient calls the server as ``testserver``: a server without sign-in refuses host names it does not know. ``tests/conftest.py`` lists
# it for the main suite; this folder is also run on its own, where that file is not loaded.
os.environ.setdefault("QCLI_ALLOWED_HOSTS", "testserver,test")

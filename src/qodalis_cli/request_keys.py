"""A key a request does not take is a 400 that names it (shared by the connections, secrets and mounts routes)."""

from __future__ import annotations

import json
from typing import Any, Optional

from fastapi.responses import JSONResponse


def refuse_unknown_keys(body: Any, allowed: list[str]) -> Optional[JSONResponse]:
    """The answer (400 ``invalid``) naming the first key of the body that the route does not take (a body that is no object is left to the route): a key that is
    ignored would let a request look like it worked.  ``None`` when every key is one the route takes."""
    if not isinstance(body, dict):
        return None
    key = next((k for k in body if k not in allowed), None)
    if key is None:
        return None
    return JSONResponse({"error": f"{json.dumps(key, ensure_ascii=False)} is not a field of this request: it takes {', '.join(allowed)}", "code": "invalid", "fields": {key: "is not a field of this request"}}, status_code=400)

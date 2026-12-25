"""``trigger.webhook`` (contract section 7d): ``POST /api/qcli/flows/hooks/<token>`` starts the flow that owns the token.  The token (32 random bytes as hex) is the
only credential; a ``secret`` in the trigger asks for ``X-Signature: sha256=<hmac of the body>`` as well."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets as _secrets
import uuid
from datetime import datetime
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions.expressions import whole_numbers
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .clock import iso_utc
from .errors import FlowsError
from .model import TRIGGER_NODE_ID
from .store import FlowsStore, Record

__all__ = ["FlowWebhooks", "HOOKS_PREFIX", "HOOK_CALLS_PER_MINUTE", "MAX_HOOK_BODY_BYTES", "create_hooks_router"]

#: Public, so outside the versioned API (the server does not let a plugin open a prefix under ``/api/v1/qcli``, as messaging and reports files do).
HOOKS_PREFIX = "/api/qcli/flows/hooks"
MAX_HOOK_BODY_BYTES = 256 * 1024
HOOK_CALLS_PER_MINUTE = 60
_DROPPED_HEADERS = {"authorization", "cookie"}
_TOKEN = re.compile(r"[0-9a-f]{64}\Z")
_SECRET_REF = re.compile(r"\{\{\s*secrets\.([A-Za-z0-9_]+)\s*\}\}\Z")


class FlowWebhooks:
    def __init__(self, store: FlowsStore, clock: Callable[[], datetime], secrets: Optional[Callable[[str], Optional[str]]] = None, wake: Optional[Callable[[], None]] = None,
                 on_drop: Optional[Callable[[str], None]] = None, logger: Any = None) -> None:
        self.store, self.clock, self.secrets, self.wake, self.on_drop, self.logger = store, clock, secrets, wake, on_drop, logger
        self._calls: dict[str, list[int]] = {}

    async def token_of(self, flow_id: str) -> str:
        """The flow's token: made on first use, so a flow without a webhook trigger never gets one."""
        have = await self.store.hook_of_flow(flow_id)
        return have if have else await self.rotate(flow_id)

    async def rotate(self, flow_id: str) -> str:
        """A new token (the old one stops working)."""
        for _ in range(3):
            token = _secrets.token_hex(32)
            if await self.store.set_hook(flow_id, token, iso_utc(self.clock())):
                return token
        raise FlowsError(500, "token_failed", "a webhook token could not be made")

    def _limited(self, token: str) -> bool:
        minute = int(self.clock().timestamp() // 60)
        entry = self._calls.get(token)
        if entry is None or entry[0] != minute:
            # The map holds one entry per token that was called this minute at most (older ones are replaced or swept)
            if len(self._calls) > 10_000:
                for key in [k for k, v in self._calls.items() if v[0] != minute]:
                    del self._calls[key]
            self._calls[token] = [minute, 1]
            return False
        entry[1] += 1
        return entry[1] > HOOK_CALLS_PER_MINUTE

    def _secret_of(self, value: Any) -> Optional[str]:
        if not isinstance(value, str) or value == "":
            return None
        ref = _SECRET_REF.match(value.strip())
        if ref is None:
            return value
        found = self.secrets(ref.group(1)) if self.secrets else None
        if not isinstance(found, str) or found == "":
            raise FlowsError(500, "secret_missing", f"the secret {ref.group(1)} of the webhook is not set")
        return found

    async def receive(self, token: str, headers: dict[str, str], body: Any, raw: Optional[bytes]) -> tuple[int, dict[str, Any]]:
        """Handles one call: the HTTP status and body."""
        not_found = (404, {"error": "not_found", "message": "webhook not found"})
        if not _TOKEN.match(token):
            return not_found
        if self._limited(token):
            return 429, {"error": "rate_limited", "message": f"at most {HOOK_CALLS_PER_MINUTE} calls a minute"}
        store = self.store
        flow_id = await store.flow_of_hook(token)
        if not flow_id:
            return not_found
        flow = await store.get_flow(flow_id)
        if not flow or not flow["enabled"] or flow["publishedVersion"] is None or flow["trigger"]["type"] != "trigger.webhook":
            return not_found
        size = len(raw) if raw is not None else len(json.dumps(body, separators=(",", ":")).encode()) if body is not None else 4
        if size > MAX_HOOK_BODY_BYTES:
            return 413, {"error": "too_large", "message": f"the body is at most {MAX_HOOK_BODY_BYTES // 1024} KB"}
        version = await store.get_version(flow["id"], flow["publishedVersion"])
        config = next((n for n in (version["definition"]["nodes"] if version else []) if n.get("id") == TRIGGER_NODE_ID), {}).get("config") or {}
        secret = self._secret_of(config.get("secret"))
        if secret:
            given = headers.get("x-signature", "")
            payload = raw if raw is not None else (b"" if body is None else json.dumps(body, separators=(",", ":")).encode())
            expected = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(given.encode(), expected.encode()):
                return 401, {"error": "bad_signature", "message": "X-Signature does not match the body"}
        if raw is not None and raw.strip():
            try:
                json.loads(raw)
            except ValueError:
                return 400, {"error": "invalid_json", "message": "the body is not JSON"}
        counts = (await store.run_counts([flow["id"]])).get(flow["id"]) or {"queued": 0, "active": 0}
        limits = flow["limits"]
        if (limits["overlap"] == "skip" and counts["queued"] + counts["active"] >= limits["maxConcurrentRuns"]) or counts["queued"] >= limits["maxQueued"]:
            if self.on_drop:
                self.on_drop(flow["id"])
            return 429, {"error": "flow_busy", "message": "the flow has too many runs queued or running"}
        lower = {k.lower(): v for k, v in headers.items() if k.lower() not in _DROPPED_HEADERS}
        data = {} if body is None else body
        now = iso_utc(self.clock())
        run: Record = {
            "id": str(uuid.uuid4()), "flowId": flow["id"], "flowName": flow["name"], "flowVersion": flow["publishedVersion"], "status": "queued", "error": None,
            "correlationId": str(uuid.uuid4()), "hops": 0, "cancelRequested": False, "startedBy": None, "createdAt": now, "startedAt": None, "completedAt": None,
            "trigger": {"kind": "webhook", "data": data, "headers": lower, "input": data}, "input": data,
            "state": {"tokens": [{"id": str(uuid.uuid4()), "nodeId": TRIGGER_NODE_ID, "visit": 1, "attempt": 1}], "vars": {}, "steps": {}, "visits": {}, "stepCount": 0},
            "output": None, "draftDefinition": None, "dedupKey": None, "wakeAt": None, "claimToken": None, "leaseUntil": None,
        }
        await store.insert_run(run)
        if self.wake:
            self.wake()
        return 202, {"runId": run["id"]}


def create_hooks_router(hooks: FlowWebhooks) -> APIRouter:
    """The public handler, mounted at :data:`HOOKS_PREFIX`."""
    router = APIRouter()

    @router.post("/{token}")
    async def receive(token: str, request: Request) -> JSONResponse:
        raw = await request.body()
        body: Any = None
        if raw.strip():
            try:
                body = whole_numbers(json.loads(raw))
            except ValueError:
                body = None  # refused by ``receive`` (after the token and signature checks): 400 invalid_json
        try:
            status, answer = await hooks.receive(token, dict(request.headers), body, raw or None)
        except FlowsError as err:
            return JSONResponse(err.to_body(), status_code=err.status)
        except Exception as err:  # noqa: BLE001
            if hooks.logger is not None:
                hooks.logger.warning("flows: a webhook call failed: %s", err)
            return JSONResponse({"error": "internal_error", "message": "the webhook failed"}, status_code=500)
        return JSONResponse(answer, status_code=status)

    return router

"""The message format of the RabbitMQ events transport (contract section 6, signed messages 3A.5): CloudEvents 1.0 structured JSON with an HMAC-SHA256 header."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any, Optional

from qodalis_cli_server_abstractions.events import CliEvent, cloud_event_to_event, event_binding_key, event_routing_key, event_to_cloud_event

#: The header that carries the signature: hex HMAC-SHA256 of the message body.
SIGNATURE_HEADER = "x-qcli-signature"
ATTEMPTS_HEADER = "x-qcli-attempts"
ERROR_HEADER = "x-qcli-error"
FAILED_AT_HEADER = "x-qcli-failed-at"
CLOUDEVENTS_CONTENT_TYPE = "application/cloudevents+json"

routing_key = event_routing_key
binding_key = event_binding_key

_HEX64 = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)


def sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def valid_signature(secret: str, body: bytes, signature: Any) -> bool:
    if not isinstance(signature, str) or not _HEX64.match(signature):
        return False
    return hmac.compare_digest(sign(secret, body).encode("ascii"), signature.lower().encode("ascii"))


def encode_event(event: CliEvent) -> bytes:
    return json.dumps(event_to_cloud_event(event), separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def decode_event(body: bytes) -> Optional[CliEvent]:
    """The event of a message body; ``None`` when it is not a CloudEvents document of ours (strict, as contract section 6 says)."""
    try:
        doc = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    event, _error = cloud_event_to_event(doc)
    return event

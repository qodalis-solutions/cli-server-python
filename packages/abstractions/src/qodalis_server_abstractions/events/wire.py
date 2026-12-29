"""Event wire formats shared by the broker transports (CloudEvents 1.0 structured JSON) and the routing keys."""

from __future__ import annotations

from typing import Any, Optional

from .qd_event import QdEvent, QdEventAudience, whole_hops

NOT_A_CLOUD_EVENT = "not a CloudEvents message"


def event_routing_key(type: str) -> str:  # noqa: A002
    """The routing key of an event on a topic exchange: its type with ``:`` replaced by ``.``."""
    return type.replace(":", ".")


def event_binding_key(pattern: str) -> str:
    """The binding key of a pattern: ``*`` is ``#``, ``ns:*`` is ``ns.#``, an exact type is its routing key."""
    if pattern == "*":
        return "#"
    if pattern.endswith(":*"):
        return f"{event_routing_key(pattern[:-2])}.#"
    return event_routing_key(pattern)


def event_to_cloud_event(event: QdEvent) -> dict[str, Any]:
    """An event as a CloudEvents 1.0 structured JSON document (the broker transports' message body)."""
    doc: dict[str, Any] = {
        "specversion": "1.0", "id": event.id, "type": event.type, "source": f"qd/{event.source}", "time": event.timestamp,
        "datacontenttype": "application/json", "data": event.data, "qdaudience": event.audience.to_dict(),
    }
    if event.correlation_id:
        doc["qdcorrelationid"] = event.correlation_id
    if event.causation_id:
        doc["qdcausationid"] = event.causation_id
    doc["qdhops"] = event.hops
    if event.requested_at:
        doc["qdrequestedat"] = event.requested_at
    return doc


#: A document with more hops than this is malformed (the bus drops an event over 16 hops; this bound keeps the number a number a person could have written).
MAX_WIRE_HOPS = 1024


def _iso_time(value: str) -> bool:
    """``time`` is an ISO 8601 / RFC 3339 timestamp (CloudEvents): a date and a time, with a ``Z`` or an offset."""
    from datetime import datetime

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return "T" in value.upper() and parsed.tzinfo is not None


def _text(v: Any) -> bool:
    return isinstance(v, str) and len(v) > 0


def cloud_event_to_event(doc: Any) -> tuple[Optional[QdEvent], Optional[str]]:
    """``(event, None)`` for a CloudEvents document, or ``(None, "not a CloudEvents message")``.  A document is refused unless it is an
    object with ``specversion`` "1.0", text ``id``, ``type`` and ``time``, a ``source`` that starts with ``qd/``, an object ``data`` (absent
    means ``{}``), an object ``qdaudience`` (absent means ``{}``), text ``qdcorrelationid`` / ``qdcausationid`` when present, and a
    whole ``qdhops`` of 0 or more (absent means 0)."""
    refused = (None, NOT_A_CLOUD_EVENT)
    if not isinstance(doc, dict) or doc.get("specversion") != "1.0" or not _text(doc.get("id")) or not _text(doc.get("type")) or not _text(doc.get("time")):
        return refused
    if not _iso_time(doc["time"]):
        return refused
    source = doc.get("source")
    if not _text(source) or not source.startswith("qd/") or len(source) == len("qd/"):
        return refused
    if "data" in doc and not isinstance(doc["data"], dict):
        return refused
    if "qdaudience" in doc and not isinstance(doc["qdaudience"], dict):
        return refused
    if "qdcorrelationid" in doc and not _text(doc["qdcorrelationid"]):
        return refused
    if "qdcausationid" in doc and not _text(doc["qdcausationid"]):
        return refused
    if "qdhops" in doc:
        hops = doc["qdhops"]
        if isinstance(hops, bool) or not (isinstance(hops, int) or (isinstance(hops, float) and hops.is_integer())) or hops < 0 or hops > MAX_WIRE_HOPS:
            return refused
    return (
        QdEvent(
            id=doc["id"], type=doc["type"], timestamp=doc["time"], data=dict(doc.get("data") or {}),
            audience=QdEventAudience.from_dict(doc.get("qdaudience")), source=source[len("qd/"):],
            correlation_id=doc.get("qdcorrelationid") or None, causation_id=doc.get("qdcausationid") or None,
            hops=whole_hops(int(doc["qdhops"])) if doc.get("qdhops") is not None else 0,
            # A delayed event released later: when it was asked for (contract 28.1); not an ISO time is left out
            requested_at=doc["qdrequestedat"] if _text(doc.get("qdrequestedat")) and _iso_time(doc["qdrequestedat"]) else None,
        ),
        None,
    )

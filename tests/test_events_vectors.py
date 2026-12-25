"""The shared events vectors (2026-12-25 events-transport-and-cache design, section 16): routing keys, retry delays, CloudEvents, group names,
audiences, wire data, socket frames, custom types.  The file is copied byte for byte from the contract folder; a case that fails is reported, never edited."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qodalis_cli_server_abstractions.config.config_types import has_cli_permission
from qodalis_cli_server_abstractions.events import (
    EVENT_GROUP_NAME,
    CliEvent,
    CliEventAudience,
    CliEventPrincipal,
    audience_allows,
    cloud_event_to_event,
    event_binding_key,
    event_retry_delay,
    event_routing_key,
    event_to_cloud_event,
    limit_wire_data,
    resolve_event_audience,
)

FILE = json.loads((Path(__file__).parent / "fixtures" / "2026-12-25-events-cache-vectors.json").read_text(encoding="utf-8"))


def expand(value):
    """``{"$repeat": [text, n]}`` stands for the text repeated n times, anywhere in a value."""
    if isinstance(value, list):
        return [expand(v) for v in value]
    if isinstance(value, dict):
        if "$repeat" in value:
            text, n = value["$repeat"]
            return text * n
        return {k: expand(v) for k, v in value.items()}
    return value


@pytest.mark.parametrize("case", FILE["routingKeys"]["types"], ids=lambda c: c["type"])
def test_routing_key(case):
    assert event_routing_key(case["type"]) == case["key"]


@pytest.mark.parametrize("case", FILE["routingKeys"]["patterns"], ids=lambda c: c["pattern"])
def test_binding_key(case):
    assert event_binding_key(case["pattern"]) == case["binding"]


@pytest.mark.parametrize("case", FILE["retryDelays"], ids=lambda c: f"attempt {c['attempt']}")
def test_retry_delay(case):
    assert event_retry_delay(case["attempt"]) / 1000 == case["seconds"]


@pytest.mark.parametrize("case", FILE["cloudEvents"]["toDocument"], ids=lambda c: c["event"]["id"])
def test_event_to_document(case):
    assert event_to_cloud_event(CliEvent.from_dict(case["event"])) == case["document"]


@pytest.mark.parametrize("case", FILE["cloudEvents"]["toEvent"], ids=lambda c: c["document"]["id"])
def test_document_to_event(case):
    event, error = cloud_event_to_event(case["document"])
    assert error is None
    assert event.to_dict() == CliEvent.from_dict(case["event"]).to_dict()


@pytest.mark.parametrize("document", FILE["cloudEvents"]["refused"], ids=lambda d: json.dumps(d)[:60])
def test_document_refused(document):
    assert cloud_event_to_event(document) == (None, "not a CloudEvents message")


def test_event_survives_the_round_trip():
    for case in FILE["cloudEvents"]["toDocument"]:
        event = CliEvent.from_dict(case["event"])
        back, error = cloud_event_to_event(event_to_cloud_event(event))
        assert error is None and back.to_dict() == event.to_dict()


@pytest.mark.parametrize("name", FILE["groupNames"]["valid"])
def test_group_name_valid(name):
    assert EVENT_GROUP_NAME.match(name)


@pytest.mark.parametrize("name", FILE["groupNames"]["invalid"], ids=lambda n: n or "(empty)")
def test_group_name_invalid(name):
    assert not EVENT_GROUP_NAME.match(name)


@pytest.mark.parametrize("index", range(len(FILE["audiences"])), ids=lambda i: f"{i}: {FILE['audiences'][i]['name']}")
def test_audience(index):
    c = FILE["audiences"][index]
    published = c["publish"]
    audience_in = None
    if published is not None:
        ids = published.get("userIds")
        audience_in = CliEventAudience(
            permission=published.get("permission"), user_id=published.get("userId"), user_ids=tuple(ids) if ids is not None else None,
        )
    audience = resolve_event_audience(c["declaration"], audience_in)
    p = c["principal"]
    principal = CliEventPrincipal(user_id=p["userId"], can=lambda perm, p=p: has_cli_permission(p["permissions"], perm)) if p else None
    assert audience_allows(audience, principal, c["signInRequired"]) is c["delivered"]


@pytest.mark.parametrize("index", range(len(FILE["wireData"])), ids=lambda i: f"{i}: {FILE['wireData'][i]['name']}")
def test_wire_data(index):
    c = FILE["wireData"][index]
    wire = limit_wire_data(c["schema"], expand(c["data"]))
    if "wire" in c:
        assert wire == c["wire"]
    if "wireBytesAtMost" in c:
        assert "truncated" not in wire
        assert len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= c["wireBytesAtMost"]


@pytest.mark.parametrize("index", range(len(FILE["socketFrames"])), ids=lambda i: f"{i}: {FILE['socketFrames'][i]['name']}")
def test_socket_frames(index):
    from qodalis_cli.services.event_socket_protocol import EventSocketProtocol

    protocol = EventSocketProtocol()
    for step in FILE["socketFrames"][index]["steps"]:
        if "send" in step:
            send = step["send"]
            assert protocol.handle(send if isinstance(send, str) else json.dumps(send)) == step["replies"]
        else:
            assert protocol.matching(step["match"]) == step["subs"]


@pytest.mark.parametrize("index", range(len(FILE["customTypes"])), ids=lambda i: f"{i}: {FILE['customTypes'][i]['name']}")
def test_custom_types(index):
    from qodalis_cli.events.custom_types import custom_type_declaration

    c = FILE["customTypes"][index]
    issues: list = []
    declaration = custom_type_declaration(expand(c["input"]), issues)
    assert (declaration is not None) == c["valid"]
    assert sorted({i["field"] for i in issues}) == ([] if c["valid"] else c["fields"])

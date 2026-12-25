"""Rules added by the review of the .NET port (contract section 22) that bind the Python server too."""

from __future__ import annotations

import asyncio
import json

import pytest

from qodalis_cli.events.memory_transport import MemoryEventTransport
from qodalis_cli_events_rabbitmq import decode_event, encode_event
from qodalis_cli_server_abstractions import CliEventAudience, CliEventPublishOptions
from qodalis_cli_server_abstractions.events import create_cli_event
from qodalis_cli_server_abstractions.events.policy import CliEventPrincipal, audience_allows
from qodalis_cli_server_abstractions.events.wire import cloud_event_to_event, event_to_cloud_event


def test_a_narrowing_to_nobody_survives_every_hop():
    event = create_cli_event("a:one", {}, CliEventAudience(authenticated=True, narrow={"userIds": []}), CliEventPublishOptions(source="test"))
    nobody = CliEventPrincipal(can=lambda p: False, user_id="u1")
    assert audience_allows(event.audience, nobody) is False
    via_wire, error = cloud_event_to_event(json.loads(json.dumps(event_to_cloud_event(event))))
    assert error is None and via_wire.audience.narrow == {"userIds": []} and audience_allows(via_wire.audience, nobody) is False
    via_rabbit = decode_event(encode_event(event))
    assert via_rabbit.audience.narrow == {"userIds": []} and audience_allows(via_rabbit.audience, nobody) is False
    # the audience the publisher narrows with (an empty tuple) is written as an empty list, not dropped
    assert CliEventAudience(user_ids=()).to_dict()["userIds"] == []


async def test_the_memory_transport_refuses_a_publish_once_it_is_stopped():
    transport = MemoryEventTransport()
    await transport.stop()
    with pytest.raises(RuntimeError, match="stopped"):
        await transport.publish([create_cli_event("a:one", {}, None, CliEventPublishOptions(source="test"))])

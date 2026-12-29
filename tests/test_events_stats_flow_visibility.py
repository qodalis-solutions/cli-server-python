"""The numbers of a flow are for a caller who may read it: the positive case (the 404 for everyone else is in test_events_queues_api)."""

from __future__ import annotations

import time
from urllib.parse import quote

from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_abstractions.events import EVENTS_SUBSCRIBERS_SERVICE, event_subscriber_key

from .command_helpers import V1, add_users, protect

E = f"{V1}/events"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_a_caller_who_may_read_the_flow_gets_its_history_and_its_row_the_others_get_404_unknown_subscriber():
    cli = create_qd_server(QdServerOptions(allow_anonymous_admin=False))
    protect(cli)
    registry = cli.builder.plugin_services.get(EVENTS_SUBSCRIBERS_SERVICE)
    registry.for_source("qodalis-server-flows").register(
        "flows.triggers", lambda: [{"kind": "flow", "pattern": "user:created", "id": "secret-id", "title": "secret flow", "readPermission": "flows:read"}],
    )
    key = event_subscriber_key({"kind": "flow", "pattern": "user:created", "source": "qodalis-server-flows", "id": "secret-id"})
    assert key == "flow~secret-id"
    with TestClient(cli.app) as c:
        tokens = add_users(c, {"admin": ["events:read", "events:admin"], "full": ["events:read", "events:admin", "flows:read"]})
        for _ in range(3):
            cli.event_bus.count_subscriber("qodalis-server-flows", "flow", "secret-id", "delivered")
        cli.event_bus.count_subscriber("qodalis-server-flows", "flow", "secret-id", "failed")
        input_ = c.portal.call(cli.event_bus.sample_input)
        cli.event_bus.stats.sample({**input_, "now": time.time()})

        allowed = c.get(f"{E}/stats/history?subscriber={quote(key)}", headers=bearer(tokens["full"]))
        assert allowed.status_code == 200
        points = allowed.json()["points"]
        assert allowed.json()["enabled"] is True and points and sum(p["delivered"] for p in points) == 3 and sum(p["failed"] for p in points) == 1

        row = c.get(f"{E}/subscribers/{quote(key)}/stats", headers=bearer(tokens["full"]))
        assert row.status_code == 200 and row.json()["key"] == key and row.json()["delivered"] == 3 and row.json()["failed"] == 1 and row.json()["title"] == "secret flow"

        for url in (f"{E}/stats/history?subscriber={quote(key)}", f"{E}/subscribers/{quote(key)}/stats"):
            hidden = c.get(url, headers=bearer(tokens["admin"]))
            assert hidden.status_code == 404 and hidden.json()["code"] == "unknown_subscriber", url
        # the numbers of every subscriber leave the flow's row out for the caller who may not read it
        listed = c.get(f"{E}/stats?subscribers=100", headers=bearer(tokens["admin"])).json()["subscribers"]
        assert all(s["key"] != key for s in listed)
        assert any(s["key"] == key for s in c.get(f"{E}/stats?subscribers=100", headers=bearer(tokens["full"])).json()["subscribers"])

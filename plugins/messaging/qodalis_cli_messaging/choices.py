"""``messaging.templates`` (template keys) and ``messaging.channels`` (email, sms, push, chat with their providers), for who may send or manage messages."""

from __future__ import annotations

from typing import Any, Callable

from qodalis_cli_server_abstractions.config import CliChoiceRegistration, CliConfigChoice


def create_messaging_choices(service: Callable[[], Any]) -> list[CliChoiceRegistration]:
    permission = ["messaging:send", "messaging:manage", "messaging:admin"]

    async def templates(request: Any) -> list[CliConfigChoice]:
        return [CliConfigChoice(value=t["key"], description=", ".join(t["channels"])) for t in await service().template_choices()]

    def channels(request: Any) -> list[CliConfigChoice]:
        return [
            CliConfigChoice(value=c["channel"], **({"description": ", ".join(c["providers"])} if c["providers"] else {"badge": "no provider"}))
            for c in service().channel_choices()
        ]

    return [
        CliChoiceRegistration(id="messaging.templates", permission=permission, provider=templates),
        CliChoiceRegistration(id="messaging.channels", permission=permission, provider=channels),
    ]

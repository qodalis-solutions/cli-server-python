"""``messaging.templates`` (template keys) and ``messaging.channels`` (email, sms, push, chat with their providers), for who may send or manage messages."""

from __future__ import annotations

from typing import Any, Callable

from qodalis_server_abstractions.config import QdChoiceRegistration, QdConfigChoice


def create_messaging_choices(service: Callable[[], Any]) -> list[QdChoiceRegistration]:
    permission = ["messaging:send", "messaging:manage", "messaging:admin"]

    async def templates(request: Any) -> list[QdConfigChoice]:
        return [QdConfigChoice(value=t["key"], description=", ".join(t["channels"])) for t in await service().template_choices()]

    def channels(request: Any) -> list[QdConfigChoice]:
        return [
            QdConfigChoice(value=c["channel"], **({"description": ", ".join(c["providers"])} if c["providers"] else {"badge": "no provider"}))
            for c in service().channel_choices()
        ]

    return [
        QdChoiceRegistration(id="messaging.templates", permission=permission, provider=templates),
        QdChoiceRegistration(id="messaging.channels", permission=permission, provider=channels),
    ]

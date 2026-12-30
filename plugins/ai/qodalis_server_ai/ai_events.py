"""The internal bus events of the plugin: they tell the other copies of the server, never a client."""

from __future__ import annotations

from qodalis_server_abstractions.events import QdEventDeclaration

#: A person stopped a conversation's turn on one copy: the copy that owns the turn aborts it.
AI_STOP_EVENT = "ai:stop"
#: An approval was decided on one copy: the copy that owns the turn goes on with it.
AI_DECIDED_EVENT = "ai:decided"

AI_EVENTS: list[QdEventDeclaration] = [
    QdEventDeclaration(AI_STOP_EVENT, "A person stopped the turn of a conversation (read by the copy of the server that runs it)", "AI assistant", audience="internal", triggers=False, history=False,
                       sample={"conversationId": "c1"}, schema={"type": "object", "properties": {"conversationId": {"type": "string"}}}),
    QdEventDeclaration(AI_DECIDED_EVENT, "An approval of a conversation was decided (read by the copy of the server that runs the turn)", "AI assistant", audience="internal", triggers=False, history=False,
                       sample={"conversationId": "c1", "userId": "u1"}, schema={"type": "object", "properties": {"conversationId": {"type": "string"}, "userId": {"type": "string"}}}),
]

"""The title of a conversation (spec 4.3 step 6): made with the small model after the first completed turn, shown to the person as a ``title`` event."""

from __future__ import annotations

import re
from typing import Any

TITLE_SYSTEM = "Write a title of at most six words for this conversation. Answer with the title only: no quotes, no full stop, in the language of the person."
MAX_TITLE = 80
MAX_QUOTED = 1500
_LEAD = re.compile(r"^[\"'`“”«»*#\s]+")
_TAIL = re.compile(r"[\"'`“”«»*\s.]+$")


def clean_title(text: str) -> str:
    """The title as a person reads it: the first line without quotes or a closing full stop, cut to 80 characters."""
    line = next((ln.strip() for ln in text.split("\n") if ln.strip()), "")
    bare = _TAIL.sub("", _LEAD.sub("", line)).strip()
    return bare[:MAX_TITLE - 1].rstrip() + "…" if len(bare) > MAX_TITLE else bare


async def make_title(runner: Any, run: Any) -> None:
    """Gives an untitled conversation a title; a failure (a budget, a provider) leaves it untitled and the turn as it ended."""
    completion = runner.deps.completion
    if completion is None or run.lost:
        return
    try:
        conversation = await runner.deps.store.conversations.get(run.conversation_id)
        if not conversation or conversation.get("title"):
            return
        stored = await runner.deps.store.messages.all(run.conversation_id)

        def say(role: str) -> str:
            m = next((m for m in stored if m["role"] == role), None)
            return " ".join(p["text"] if p["kind"] == "text" else "" for p in m["parts"])[:MAX_QUOTED] if m else ""

        asked = say("user")
        if not asked.strip():
            return
        out = await completion.generate(purpose="title", user_id=run.user_id, conversation_id=run.conversation_id, which="small", system=TITLE_SYSTEM,
                                        messages=[{"role": "user", "parts": [{"kind": "text", "text": f"Person: {asked}\nAssistant: {say('assistant')}"}]}],
                                        max_output_tokens=40, signal=runner.background_signal)
        title = clean_title(out["text"])
        if not title:
            return
        # Another turn may have named it meanwhile
        again = await runner.deps.store.conversations.get(run.conversation_id)
        if again and again.get("title"):
            return
        await runner.deps.store.conversations.update(run.conversation_id, {"title": title})
        await runner.emit(run.conversation_id, "title", {"title": title})
    except Exception as error:  # noqa: BLE001
        runner._debug(f"ai: no title for conversation {run.conversation_id}: {error}")

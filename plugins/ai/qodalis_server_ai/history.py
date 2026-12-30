"""The stored messages as a provider takes them (the summary of a long history comes with the completion service, a later task)."""

from __future__ import annotations

from typing import Any, Optional, Sequence

from .results import MODEL_RESULT_LIMIT
from .truncate import truncate_middle


def to_model_messages(stored: Sequence[dict[str, Any]], provider_type: Optional[str] = None) -> list[dict[str, Any]]:
    """Reasoning and provider data only go back to the provider that made them; results are cut to 20000 characters."""
    out: list[dict[str, Any]] = []
    for m in stored:
        if m["role"] == "user":
            out.append({"role": "user", "parts": m["parts"]})
        elif m["role"] == "assistant":
            data = m.get("providerData")
            same = provider_type is not None and data is not None and data.get("type") == provider_type
            out.append({"role": "assistant", "parts": m["parts"] if same else [p for p in m["parts"] if p["kind"] != "reasoning"], **({"providerData": data} if same and data else {})})
        elif m.get("result"):
            r = m["result"]
            out.append({"role": "tool", "callId": r["callId"], "text": truncate_middle(r["text"], MODEL_RESULT_LIMIT)[0], "isError": r["isError"]})
    return out

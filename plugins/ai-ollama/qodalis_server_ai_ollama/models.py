"""The capability table of the Ollama provider, used ONLY for a model whose ``POST /api/show`` lists no capabilities (an older server, or ``show`` unreadable):
``show`` always wins.  It is keyed by the whole family name (the part of the model name after the last ``/`` and before the ``:``), and says what the model
families are documented to do.  Sources, read on 2026-12-30: ollama.com/search?c=tools, ?c=vision and ?c=thinking (the library's capability filters), and the
Ollama documentation (docs/capabilities/tool-calling.mdx, thinking.mdx, vision.mdx; docs/api.md) for the families its examples name (llama3.1, llama3.2,
llama3.3, qwen3, gpt-oss, gemma4).  A model in no row is conservative: ``tools`` false."""

from __future__ import annotations

from typing import Optional

_T = {"tools": True, "images": False, "reasoning": False}
_TR = {"tools": True, "images": False, "reasoning": True}
_TIR = {"tools": True, "images": True, "reasoning": True}
_I = {"tools": False, "images": True, "reasoning": False}

_FAMILIES: dict[str, dict[str, bool]] = {
    # named by the documentation's examples
    "llama3.1": _T,
    "llama3.2": _T,
    "llama3.3": _T,
    "qwen3": _TR,
    "gpt-oss": _TR,
    "gemma4": _TIR,
    # tools and thinking in the library filters, with vision where the vision filter lists them
    "bonsai-2": _TIR,
    "deepseek-v4.1-flash": _TIR,
    "ergo": _TR,
    "flint-1.1": _TR,
    "glm-5.3": _TR,
    "glm-5.3-flash": _TIR,
    "glm-5.4": _TIR,
    "inkling-2-mini": _TIR,
    "lfm3": _TR,
    "medgemma2": _TIR,
    "mimo-v2.6": _TIR,
    "mistral-5-flash": _TR,
    "mistral-5-nano": _TR,
    "muse-glimmer": _TIR,
    "muse-glimmer-1.5": _TIR,
    "nemotron-3.5-lightning": _TR,
    "ornith-1.5": _TIR,
    "qwen3.8": _TIR,
    "qwen3.8-flash-next": _TIR,
    "qwen4": _TIR,
    "ripple-preview": _TR,
    # vision only
    "molmo3": _I,
    "molmoweb2": _I,
}


def family_of(model_name: str) -> str:
    """The family name of a model name: no namespace, no tag (``hf.co/someone/gpt-oss:20b`` is ``gpt-oss``)."""
    last = model_name[model_name.rfind("/") + 1:]
    colon = last.find(":")
    return (last[:colon] if colon >= 0 else last).lower()


def table_capabilities(model_name: str) -> Optional[dict[str, bool]]:
    """What the table says of a model, or ``None`` when its family is in no row."""
    row = _FAMILIES.get(family_of(model_name))
    return dict(row) if row else None

"""Runs a command line through its processor's ``handle_output`` with an interactive output that answers the prompts,
as the web terminal does on ``/execute/stream``."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any

from qodalis_cli_server_abstractions import (
    CliProcessCommand,
    CliPromptUnavailableError,
    CliStreamingOutput,
    command_matches,
    render_plain_text,
    split_shell_words,
)

_FLAG = re.compile(r"^--?([A-Za-z][\w-]*)$")
#: An answer that cancels the prompt (Ctrl+C).
CANCEL = object()


@dataclass
class InteractiveResult:
    exit_code: int
    blocks: list[dict[str, Any]]
    prompts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def plain(self) -> str:
        """The blocks as a v1 client sees them (the progress by its final label)."""
        final: dict[str, dict[str, Any]] = {}
        order: list[Any] = []
        for b in self.blocks:
            key = b.get("id") or id(b)
            if key not in final:
                order.append(key)
            final[key] = b
        return render_plain_text([final[k] for k in order])


def run_interactive(result: Any, line: str, answers: list[Any]) -> InteractiveResult:
    """Runs ``line`` (sub-commands, positionals, ``--flag value``) with each prompt answered by the next of
    ``answers`` (:data:`CANCEL` cancels it)."""
    command, *words = split_shell_words(line)
    processor = result.registry.find_processor(command)
    chain: list[str] = []
    positionals: list[str] = []
    args: dict[str, Any] = {}
    i = 0
    while i < len(words):
        w = words[i]
        flag = _FLAG.match(w)
        if flag:
            nxt = words[i + 1] if i + 1 < len(words) else None
            if nxt is not None and not re.match(r"^--?[A-Za-z]", nxt):
                args[flag.group(1)] = nxt
                i += 2
            else:
                args[flag.group(1)] = True
                i += 1
            continue
        sub = None
        if not positionals:
            sub = next((p for p in (processor.processors or []) if command_matches(p, w)), None)
        if sub is not None:
            chain.append(w)
            processor = sub
        else:
            positionals.append(w)
        i += 1
    blocks: list[dict[str, Any]] = []
    prompts: list[dict[str, Any]] = []
    pending = list(answers)

    async def handler(prompt: dict[str, Any]) -> dict[str, Any]:
        prompts.append(prompt)
        answer = pending.pop(0)
        return {"cancelled": True} if answer is CANCEL else {"value": answer}

    out = CliStreamingOutput(blocks.append, interactive=True, args=args, prompt_handler=handler)
    cmd = CliProcessCommand(
        command=command, raw_command=line, value=" ".join(positionals) or None, args=args, chain_commands=chain,
        positionals=positionals,
    )

    async def run() -> int:
        try:
            code = await processor.handle_output(cmd, out)
        except CliPromptUnavailableError as exc:  # pragma: no cover - interactive
            out.error(str(exc))
            return 1
        return 0 if code is None else int(code)

    code = asyncio.run(run())
    return InteractiveResult(code, blocks, prompts)

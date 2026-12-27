"""``commands.executor``: the server's command executor for plugins, which run commands as a caller they name."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, ClassVar, Optional

from qodalis_cli_server_abstractions import (
    CliCaller,
    command_matches,
    missing_permissions,
    split_shell_words,
)
from qodalis_cli_server_abstractions.cli_caller import is_flow_caller
from qodalis_cli_server_abstractions.command_access import ICliPluginCommandExecutor
from qodalis_cli_server_abstractions.config import has_cli_permission

from ..abstractions import CliProcessCommand, ICliCommandProcessor
from ..models.cli_server_output import CliServerTextOutput
from ..models.cli_server_response import CliServerResponse
from .cli_command_executor_service import ICliCommandExecutorService, executing_as
from .cli_command_registry import ICliCommandRegistry

COMMANDS_EXECUTE = "commands:execute"
_FLAG = re.compile(r"^--?([A-Za-z][\w-]*)(?:=([\s\S]*))?$")
#: A word that starts another flag (a negative number such as ``-5`` does not).
_FLAG_START = re.compile(r"^--?[A-Za-z]")


def parse_raw_command(registry: ICliCommandRegistry, raw: str) -> CliProcessCommand:
    """Parses a raw command line the way the web terminal sends it (``raw_command`` stays the line as given):

    - The leading words that name sub-commands are the chain; the first word that does not (a flag, a value) ends it, so a
      sub-command's name after that is a positional.
    - A flag is read by the ``parameters`` of the processors along the chain (by name or alias; an alias is stored under the
      parameter's name).  A **boolean** flag never takes the next word: ``--yes nightly`` leaves ``nightly`` a positional;
      ``--yes=false`` / ``--yes=true`` set it explicitly, as real booleans (as MCP delivers them).
    - Any other flag, declared or not, takes the next word as its value unless that word starts another flag; ``-5`` and
      ``-0.5`` are values.  At the end of the line, or before another flag, it is ``True``.  ``--name=value`` always sets
      ``value``.  Values stay strings (the server does not coerce them for the HTTP path either).
    - ``--`` ends flag parsing: everything after it is a positional.
    - Words are split as a shell does, so a quoted word with spaces stays one word.
    """
    words = split_shell_words(raw)
    name = words[0] if words else ""
    words = words[1:]
    chain: list[str] = []
    positionals: list[str] = []
    args: dict[str, Any] = {}
    root = registry.find_processor(name) if name else None
    descriptors: list[Any] = list(getattr(root, "parameters", None) or [])
    processor: Optional[ICliCommandProcessor] = root
    i = 0
    while i < len(words) and not words[i].startswith("-"):
        sub = next((p for p in (getattr(processor, "processors", None) or []) if command_matches(p, words[i])), None)
        if sub is None:
            break
        chain.append(words[i])
        processor = sub
        descriptors.extend(getattr(sub, "parameters", None) or [])
        i += 1

    def strip(flag: str) -> str:
        return flag.lstrip("-").lower()

    def describe(flag: str) -> Any:
        lower = flag.lower()
        return next(
            (d for d in descriptors if d.name.lower() == lower or any(strip(a) == lower for a in (getattr(d, "aliases", None) or []))),
            None,
        )

    while i < len(words):
        word = words[i]
        if word == "--":
            positionals.extend(words[i + 1:])
            break
        flag = _FLAG.match(word)
        if not flag:
            positionals.append(word)
            i += 1
            continue
        descriptor = describe(flag.group(1))
        key = descriptor.name if descriptor is not None else flag.group(1)
        explicit = flag.group(2)
        if descriptor is not None and str(getattr(descriptor, "type", "") or "").lower() == "boolean":
            if explicit is None:
                args[key] = True
            elif explicit.lower() == "false":
                args[key] = False
            elif explicit.lower() == "true":
                args[key] = True
            else:
                args[key] = explicit
        elif explicit is not None:
            args[key] = explicit
        elif i + 1 < len(words) and words[i + 1] != "--" and not _FLAG_START.match(words[i + 1]):
            i += 1
            args[key] = words[i]
        else:
            args[key] = True
        i += 1
    value = " ".join(positionals)
    return CliProcessCommand(
        command=name, raw_command=raw.strip(), value=value or None, args=args, chain_commands=chain, positionals=positionals,
    )


def processor_permissions(registry: ICliCommandRegistry, command: str, chain: list[str]) -> list[str]:
    """Collects ``required_permissions`` along the resolved processor chain."""
    root = registry.find_processor(command) if command else None
    if root is None:
        return []
    out: list[str] = list(getattr(root, "required_permissions", None) or [])
    current: ICliCommandProcessor = root
    for sub in chain or []:
        subs = current.processors or []
        child = next((p for p in subs if p.command.lower() == sub.lower()), None) or next(
            (p for p in subs if command_matches(p, sub)), None,
        )
        if child is None:
            break
        out.extend(getattr(child, "required_permissions", None) or [])
        current = child
    return out


@dataclass
class _CallerAuth:
    """The auth context of a caller a plugin names: what ``get_cli_caller()`` reads and processors ask (``can``)."""

    user: Any
    permissions: list[str]
    session: Any = None
    api_token: Any = None
    #: Set when a step of a flow run acts (``CliCaller.flow``).
    flow: Any = None

    def can(self, permission: str) -> bool:
        return has_cli_permission(self.permissions, permission)


@dataclass
class _FlowCallerAuth(_CallerAuth):
    """The auth context of a step of a flow run (made only from a caller the flows engine made, ``FlowCaller``): its class is the marker."""

    _qcli_flow_identity: ClassVar[bool] = True


def auth_of(caller: CliCaller) -> _CallerAuth:
    """The auth context that makes ``get_cli_caller()`` answer ``caller`` while a command runs."""
    cls = _FlowCallerAuth if is_flow_caller(caller) else _CallerAuth
    return cls(
        user=SimpleNamespace(id=caller.user_id, name=caller.user_name),
        permissions=list(caller.permissions or []),
        session=SimpleNamespace(id=caller.session_id) if caller.session_id else None,
        api_token=SimpleNamespace(id=caller.token_id) if caller.token_id else None,
        flow=dict(caller.flow) if caller.flow and is_flow_caller(caller) else None,
    )


class CliPluginCommandExecutorService(ICliPluginCommandExecutor):
    """``commands.executor``: runs a raw command line as a caller (see :class:`ICliPluginCommandExecutor`)."""

    def __init__(self, registry: ICliCommandRegistry, executor: ICliCommandExecutorService) -> None:
        self._registry = registry
        # Publishes ``command:executed`` itself (for every command it runs that exists), as for a request
        self._executor = executor

    def required_permissions(self, raw_command: str) -> list[str]:
        command = parse_raw_command(self._registry, raw_command)
        return [COMMANDS_EXECUTE, *processor_permissions(self._registry, command.command, command.chain_commands)]

    def text(self, response: Any) -> str:
        from ..mcp.commands import render_outputs

        outputs = [o if isinstance(o, dict) else o.model_dump(by_alias=True, exclude_none=True) for o in response.outputs or []]
        return render_outputs(outputs)

    async def execute(
        self, raw_command: str, caller: CliCaller, cancellation_event: Optional[asyncio.Event] = None,
    ) -> CliServerResponse:
        command = parse_raw_command(self._registry, raw_command)
        missing = missing_permissions(
            [COMMANDS_EXECUTE, *processor_permissions(self._registry, command.command, command.chain_commands)],
            caller.permissions,
        )
        if missing:
            return CliServerResponse(
                exitCode=1,
                outputs=[CliServerTextOutput(value=f"permission_denied: {', '.join(missing)}", style="error")],
            )
        with executing_as(auth_of(caller)):
            return await self._executor.execute_async(command, cancellation_event)

from __future__ import annotations

from qodalis_cli import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliProcessCommand,
    ICliCommandParameterDescriptor,
    ICliCommandProcessor,
)
from qodalis_cli_server_abstractions import CliOutput
from qodalis_cli_server_abstractions.cli_output import json_number


def _operands(command: CliProcessCommand) -> tuple[float, float] | None:
    """``--a`` and ``--b`` as numbers; ``None`` when either is not one."""
    try:
        a, b = float(command.args.get("a")), float(command.args.get("b"))
    except (TypeError, ValueError):
        return None
    if a != a or b != b:  # NaN
        return None
    return a, b


def _write(command: CliProcessCommand, out: CliOutput, sign: str) -> int:
    """``<a> <sign> <b> = <result>``, numbers as JavaScript prints them (``2 * 3.5 = 7``)."""
    operands = _operands(command)
    if operands is None:
        out.error("Error: --a and --b must be numbers")
        return 1
    a, b = operands
    result = a + b if sign == "+" else a * b
    out.text(f"{json_number(a)} {sign} {json_number(b)} = {json_number(result)}")
    return 0


class _CliMathAddProcessor(CliCommandProcessor):
    @property
    def command(self) -> str:
        return "add"

    @property
    def description(self) -> str:
        return "Adds two numbers"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="a", description="First number", required=True, type="number"),
            CliCommandParameterDescriptor(name="b", description="Second number", required=True, type="number"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return _write(command, out, "+")


class _CliMathMultiplyProcessor(CliCommandProcessor):
    @property
    def command(self) -> str:
        return "multiply"

    @property
    def description(self) -> str:
        return "Multiplies two numbers"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="a", description="First number", required=True, type="number"),
            CliCommandParameterDescriptor(name="b", description="Second number", required=True, type="number"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return _write(command, out, "*")


class CliMathCommandProcessor(CliCommandProcessor):
    @property
    def command(self) -> str:
        return "math"

    @property
    def description(self) -> str:
        return "Performs basic math operations"

    @property
    def allow_unlisted_commands(self) -> bool:
        return False

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return [_CliMathAddProcessor(), _CliMathMultiplyProcessor()]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        out.error("Error: usage: math add|multiply --a <number> --b <number>")
        return 1

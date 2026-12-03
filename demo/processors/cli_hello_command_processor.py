from __future__ import annotations


from qodalis_cli import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliProcessCommand,
    ICliCommandParameterDescriptor,
    get_positional_text,
)
from qodalis_cli_server_abstractions import CliOutput


class CliHelloCommandProcessor(CliCommandProcessor):
    @property
    def command(self) -> str:
        return "hello"

    @property
    def description(self) -> str:
        return "Greets the user"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(
                name="name",
                description="Name to greet",
                required=False,
                type="string",
                aliases=["-n"],
                default_value="World",
            ),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        name = command.args.get("name", get_positional_text(command) or "World")
        out.text(f"Hello, {name}!")
        return 0

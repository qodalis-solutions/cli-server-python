from __future__ import annotations

import json
from typing import Any

from qodalis_server_abstractions import (
    get_positional_text,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandParameterDescriptor,
    ICliCommandProcessor,
    col,
)

from ..permissions import AWS_WRITE
from ..services.aws_credential_manager import AwsCredentialManager
from ..utils.output_helpers import (
    iso_date,
    json_safe,
    region_of,
    with_progress,
    write_error,
    write_list,
    write_sub_commands,
)


class _LambdaListProcessor(CliCommandProcessor):
    """Lists all Lambda functions with runtime and memory details."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "list"

    @property
    def description(self) -> str:
        return "List Lambda functions"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The functions: a typed table (Memory in bytes), rows open ``aws lambda logs <name>``."""
        client = self._credential_manager.get_client("lambda", region=region_of(command))
        try:
            response = with_progress(out, command, "Listing Lambda functions ...", client.list_functions)
        except Exception as exc:
            return write_error(out, f"Failed to list Lambda functions: {exc}")
        functions = response.get("Functions", [])
        if not functions:
            out.info("No Lambda functions found.")
            return 0

        def memory(fn: dict[str, Any]) -> int | None:
            size = fn.get("MemorySize")
            return size * 1048576 if isinstance(size, (int, float)) and not isinstance(size, bool) else None

        return write_list(
            out, command,
            raw=functions,
            text_rows=[
                [fn.get("FunctionName", "(unknown)"), fn.get("Runtime", "(unknown)"), str(fn.get("MemorySize", "(unknown)")),
                 fn.get("LastModified", "(unknown)")]
                for fn in functions
            ],
            rows=[[fn.get("FunctionName"), fn.get("Runtime"), memory(fn), iso_date(fn.get("LastModified"))] for fn in functions],
            columns=[col.text("Name"), col.text("Runtime"), col.bytes("Memory"), col.datetime("Last Modified")],
            row_command=[f"aws lambda logs {fn['FunctionName']}" if fn.get("FunctionName") else None for fn in functions],
        )


class _LambdaInvokeProcessor(CliCommandProcessor):
    """Invokes a Lambda function and returns the result."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    required_permissions = [AWS_WRITE]

    @property
    def command(self) -> str:
        return "invoke"

    @property
    def description(self) -> str:
        return "Invoke a Lambda function"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="payload", description="JSON payload to send to the function", required=False, type="string", aliases=["-p"]),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Invokes the function with an optional payload: a json block StatusCode, ExecutedVersion, Result."""
        function_name = get_positional_text(command)
        if not function_name:
            return write_error(out, "Function name is required. Usage: lambda invoke <function-name>")
        client = self._credential_manager.get_client("lambda", region=region_of(command))
        payload_str = command.args.get("payload")
        params: dict[str, Any] = {"FunctionName": function_name}
        if payload_str:
            params["Payload"] = str(payload_str).encode("utf-8")
        try:
            response = with_progress(out, command, f"Invoking {function_name} ...", lambda: client.invoke(**params))
            if response.get("FunctionError"):
                error_body = response["Payload"].read().decode("utf-8") if response.get("Payload") else "(no details)"
                return write_error(out, f"Function error ({response['FunctionError']}): {error_body}")
            result_body = response["Payload"].read().decode("utf-8") if response.get("Payload") else "null"
        except Exception as exc:
            return write_error(out, f"Failed to invoke function: {exc}")
        try:
            parsed = json.loads(result_body)
        except (json.JSONDecodeError, ValueError):
            parsed = result_body
        out.json(json_safe({
            "StatusCode": response.get("StatusCode"),
            "ExecutedVersion": response.get("ExecutedVersion", "(unknown)"),
            "Result": parsed,
        }))
        return 0


class _LambdaLogsProcessor(CliCommandProcessor):
    """Fetches recent CloudWatch logs for a Lambda function."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "logs"

    @property
    def description(self) -> str:
        return "View recent logs for a Lambda function"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="limit", description="Maximum number of log events (default: 50)", required=False, type="number", aliases=["-l"], default_value="50"),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The events of ``/aws/lambda/<name>``: a table Time (datetime), Message."""
        function_name = get_positional_text(command)
        if not function_name:
            return write_error(out, "Function name is required. Usage: lambda logs <function-name>")
        try:
            limit = int(command.args.get("limit", 50))
        except (ValueError, TypeError):
            return write_error(out, "--limit must be a positive number.")
        if limit <= 0:
            return write_error(out, "--limit must be a positive number.")
        client = self._credential_manager.get_client("logs", region=region_of(command))
        log_group_name = f"/aws/lambda/{function_name}"
        try:
            response = with_progress(out, command, f"Fetching logs from {log_group_name} ...",
                                     lambda: client.filter_log_events(logGroupName=log_group_name, limit=limit))
        except Exception as exc:
            return write_error(out, f"Failed to fetch logs: {exc}")
        events = response.get("events", [])
        if not events:
            out.info(f"No log events found for {log_group_name}.")
            return 0
        out.table(
            [[iso_date(e.get("timestamp")), (e.get("message") or "").rstrip()] for e in events],
            [col.datetime("Time"), col.text("Message")],
        )
        return 0


class AwsLambdaProcessor(CliCommandProcessor):
    """Parent processor for Lambda sub-commands (list, invoke, logs)."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._sub_processors: list[ICliCommandProcessor] = [
            _LambdaListProcessor(credential_manager),
            _LambdaInvokeProcessor(credential_manager),
            _LambdaLogsProcessor(credential_manager),
        ]

    @property
    def command(self) -> str:
        return "lambda"

    @property
    def description(self) -> str:
        return "AWS Lambda operations — list, invoke, and view logs"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        """Returns sub-processors for Lambda operations."""
        return self._sub_processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return write_sub_commands(out, "aws lambda", self.description, self._sub_processors)

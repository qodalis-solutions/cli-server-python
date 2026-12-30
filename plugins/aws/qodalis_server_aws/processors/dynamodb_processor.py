from __future__ import annotations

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

from ..services.aws_credential_manager import AwsCredentialManager
from ..utils.output_helpers import (
    DYNAMODB_TABLE_TONES,
    iso_date,
    json_safe,
    region_of,
    with_progress,
    write_error,
    write_list,
    write_sub_commands,
)


class _DynamoDbTablesProcessor(CliCommandProcessor):
    """Lists all DynamoDB table names."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "tables"

    @property
    def description(self) -> str:
        return "List DynamoDB tables"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The tables: a table Table; rows open ``aws dynamodb describe <table>``."""
        client = self._credential_manager.get_client("dynamodb", region=region_of(command))
        try:
            response = with_progress(out, command, "Listing DynamoDB tables ...", client.list_tables)
        except Exception as exc:
            return write_error(out, f"Failed to list DynamoDB tables: {exc}")
        table_names = response.get("TableNames", [])
        if not table_names:
            out.info("No DynamoDB tables found.")
            return 0
        return write_list(
            out, command,
            raw=table_names,
            text_items=table_names,
            rows=[[name] for name in table_names],
            columns=[col.text("Table")],
            row_command=[f"aws dynamodb describe {name}" for name in table_names],
        )


class _DynamoDbDescribeProcessor(CliCommandProcessor):
    """Describes a DynamoDB table's metadata and key schema."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "describe"

    @property
    def description(self) -> str:
        return "Describe a DynamoDB table"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """A heading and a typed key-value of the table; action Scan."""
        table_name = get_positional_text(command)
        if not table_name:
            return write_error(out, "Table name is required. Usage: dynamodb describe <table-name>")
        client = self._credential_manager.get_client("dynamodb", region=region_of(command))
        try:
            response = with_progress(out, command, f"Describing table {table_name} ...",
                                     lambda: client.describe_table(TableName=table_name))
        except Exception as exc:
            return write_error(out, f"Failed to describe DynamoDB table: {exc}")
        table = response.get("Table")
        if not table:
            return write_error(out, f'Table "{table_name}" not found.')
        key_schema = ", ".join(
            f"{k.get('AttributeName', '')} ({k.get('KeyType', '')})" for k in table.get("KeySchema", []) or []
        )
        out.heading(str(table.get("TableName") or table_name), icon="db")
        out.key_value([
            {"key": "TableName", "value": table.get("TableName", "(unknown)")},
            {"key": "TableStatus", "value": table.get("TableStatus"), "type": "status", "tones": DYNAMODB_TABLE_TONES},
            {"key": "ItemCount", "value": table.get("ItemCount", 0), "type": "number"},
            {"key": "TableSizeBytes", "value": table.get("TableSizeBytes", 0), "type": "bytes"},
            {"key": "KeySchema", "value": key_schema},
            {"key": "CreationDateTime", "value": iso_date(table.get("CreationDateTime")), "type": "datetime"},
        ])
        out.actions([{"label": "Scan", "command": f"aws dynamodb scan {table_name}"}])
        return 0


class _DynamoDbScanProcessor(CliCommandProcessor):
    """Scans items from a DynamoDB table."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "scan"

    @property
    def description(self) -> str:
        return "Scan items from a DynamoDB table"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="limit", description="Maximum number of items to return (default: 25)", required=False, type="number", aliases=["-l"], default_value="25"),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The scanned items as a json block (DynamoDB JSON)."""
        table_name = get_positional_text(command)
        if not table_name:
            return write_error(out, "Table name is required. Usage: dynamodb scan <table-name>")
        try:
            limit = int(command.args.get("limit", 25))
        except (ValueError, TypeError):
            limit = 25
        client = self._credential_manager.get_client("dynamodb", region=region_of(command))
        try:
            response = with_progress(out, command, f"Scanning {table_name} ...",
                                     lambda: client.scan(TableName=table_name, Limit=limit))
        except Exception as exc:
            return write_error(out, f"Failed to scan DynamoDB table: {exc}")
        out.json(json_safe(response.get("Items", [])))
        return 0


class _DynamoDbQueryProcessor(CliCommandProcessor):
    """Queries items from a DynamoDB table using a key condition expression."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "query"

    @property
    def description(self) -> str:
        return "Query items from a DynamoDB table"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="key", description="KeyConditionExpression for the query", required=True, type="string", aliases=["-k"]),
            CliCommandParameterDescriptor(name="filter", description="FilterExpression for the query", required=False, type="string", aliases=["-f"]),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The matching items as a json block (DynamoDB JSON)."""
        table_name = get_positional_text(command)
        if not table_name:
            return write_error(out, "Table name is required. Usage: dynamodb query <table-name> --key <expression>")
        key_condition = command.args.get("key")
        if not key_condition:
            return write_error(out, "--key (KeyConditionExpression) is required. Usage: dynamodb query <table-name> --key <expression>")
        kwargs: dict[str, Any] = {"TableName": table_name, "KeyConditionExpression": str(key_condition)}
        filter_expression = command.args.get("filter")
        if filter_expression:
            kwargs["FilterExpression"] = str(filter_expression)
        client = self._credential_manager.get_client("dynamodb", region=region_of(command))
        try:
            response = with_progress(out, command, f"Querying {table_name} ...", lambda: client.query(**kwargs))
        except Exception as exc:
            return write_error(out, f"Failed to query DynamoDB table: {exc}")
        out.json(json_safe(response.get("Items", [])))
        return 0


class AwsDynamoDbProcessor(CliCommandProcessor):
    """Parent processor for DynamoDB sub-commands (tables, describe, scan, query)."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._sub_processors: list[ICliCommandProcessor] = [
            _DynamoDbTablesProcessor(credential_manager),
            _DynamoDbDescribeProcessor(credential_manager),
            _DynamoDbScanProcessor(credential_manager),
            _DynamoDbQueryProcessor(credential_manager),
        ]

    @property
    def command(self) -> str:
        return "dynamodb"

    @property
    def description(self) -> str:
        return "AWS DynamoDB operations — tables, describe, scan, query"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        """Returns sub-processors for DynamoDB operations."""
        return self._sub_processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return write_sub_commands(out, "aws dynamodb", self.description, self._sub_processors)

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
    ALARM_STATE_TONES,
    iso_date,
    region_of,
    with_progress,
    write_error,
    write_list,
    write_sub_commands,
)


class _CloudWatchAlarmsProcessor(CliCommandProcessor):
    """Lists CloudWatch metric alarms."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "alarms"

    @property
    def description(self) -> str:
        return "List CloudWatch alarms"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The alarms: a typed table (State a status), rows open ``aws cloudwatch metrics <namespace>``."""
        client = self._credential_manager.get_client("cloudwatch", region=region_of(command))
        try:
            response = with_progress(out, command, "Listing alarms ...", client.describe_alarms)
        except Exception as exc:
            return write_error(out, f"Failed to list alarms: {exc}")
        alarms = response.get("MetricAlarms", [])
        if not alarms:
            out.info("No alarms found.")
            return 0
        return write_list(
            out, command,
            raw=alarms,
            text_rows=[
                [a.get("AlarmName", "(unknown)"), a.get("StateValue", "(unknown)"), a.get("MetricName", "(unknown)"),
                 a.get("Namespace", "(unknown)")]
                for a in alarms
            ],
            rows=[[a.get("AlarmName"), a.get("StateValue"), a.get("MetricName"), a.get("Namespace")] for a in alarms],
            columns=[col.text("Name"), col.status("State", ALARM_STATE_TONES), col.text("Metric"), col.text("Namespace")],
            row_command=[f"aws cloudwatch metrics {a['Namespace']}" if a.get("Namespace") else None for a in alarms],
        )


class _CloudWatchLogsProcessor(CliCommandProcessor):
    """Fetches log events from a CloudWatch log group."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "logs"

    @property
    def description(self) -> str:
        return "Fetch log events from a CloudWatch log group"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="filter", description="Filter pattern for log events", required=False, type="string", aliases=["-f"]),
            CliCommandParameterDescriptor(name="limit", description="Maximum number of events to return (default: 50)", required=False, type="number", aliases=["-l"], default_value="50"),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The events of a log group: a table Time (datetime), Message."""
        log_group_name = get_positional_text(command)
        if not log_group_name:
            return write_error(out, "Log group name is required. Usage: cloudwatch logs <log-group>")
        client = self._credential_manager.get_client("logs", region=region_of(command))
        try:
            limit = int(command.args.get("limit", 50))
        except (ValueError, TypeError):
            limit = 50
        kwargs: dict[str, Any] = {"logGroupName": log_group_name, "limit": limit}
        filter_pattern = command.args.get("filter")
        if filter_pattern:
            kwargs["filterPattern"] = str(filter_pattern)
        try:
            response = with_progress(out, command, f"Fetching log events from {log_group_name} ...",
                                     lambda: client.filter_log_events(**kwargs))
        except Exception as exc:
            return write_error(out, f"Failed to fetch log events: {exc}")
        events = response.get("events", [])
        if not events:
            out.info("No log events found.")
            return 0
        out.table(
            [[iso_date(e.get("timestamp")), (e.get("message") or "").rstrip()] for e in events],
            [col.datetime("Time"), col.text("Message")],
        )
        return 0


class _CloudWatchMetricsProcessor(CliCommandProcessor):
    """Lists CloudWatch metrics for a given namespace."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "metrics"

    @property
    def description(self) -> str:
        return "List CloudWatch metrics for a namespace"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The metrics of a namespace: a table Metric, Dimensions (tags)."""
        namespace = get_positional_text(command)
        if not namespace:
            return write_error(out, "Namespace is required. Usage: cloudwatch metrics <namespace>")
        client = self._credential_manager.get_client("cloudwatch", region=region_of(command))
        try:
            response = with_progress(out, command, f"Listing metrics in {namespace} ...",
                                     lambda: client.list_metrics(Namespace=namespace))
        except Exception as exc:
            return write_error(out, f"Failed to list metrics: {exc}")
        metrics = response.get("Metrics", [])
        if not metrics:
            out.info(f'No metrics found for namespace "{namespace}".')
            return 0

        def dimensions(m: dict[str, Any]) -> list[str]:
            return [f"{d.get('Name', '')}={d.get('Value', '')}" for d in m.get("Dimensions", []) or []]

        return write_list(
            out, command,
            raw=metrics,
            text_rows=[[m.get("MetricName", "(unknown)"), ", ".join(dimensions(m))] for m in metrics],
            rows=[[m.get("MetricName"), dimensions(m)] for m in metrics],
            columns=[col.text("Metric"), col.tags("Dimensions")],
        )


class AwsCloudWatchProcessor(CliCommandProcessor):
    """Parent processor for CloudWatch sub-commands (alarms, logs, metrics)."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._sub_processors: list[ICliCommandProcessor] = [
            _CloudWatchAlarmsProcessor(credential_manager),
            _CloudWatchLogsProcessor(credential_manager),
            _CloudWatchMetricsProcessor(credential_manager),
        ]

    @property
    def command(self) -> str:
        return "cloudwatch"

    @property
    def description(self) -> str:
        return "Amazon CloudWatch — alarms, logs, and metrics"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        """Returns sub-processors for alarms, logs, and metrics."""
        return self._sub_processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return write_sub_commands(out, "aws cloudwatch", self.description, self._sub_processors)

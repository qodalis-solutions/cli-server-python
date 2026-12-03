"""Shared pieces of the aws commands' output v2 (``handle_output``): the ``--output`` formats, progress around AWS
calls, errors, the confirm of destructive commands, sub-command lists and status tones."""

from __future__ import annotations

import base64
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Sequence, TypeVar

from qodalis_cli_server_abstractions import (
    CliCommandParameterDescriptor,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
)

T = TypeVar("T")


def get_output_format(command: CliProcessCommand) -> str:
    """``json``, ``text`` or ``table`` (anything else, also the old default ``list``, is ``table``)."""
    fmt = (command.args or {}).get("output")
    if fmt in ("json", "table", "text"):
        return fmt  # type: ignore[return-value]
    return "table"


def is_dry_run(command: CliProcessCommand) -> bool:
    """Whether ``--dry-run`` is set."""
    args = command.args or {}
    return args.get("dry-run") is True or args.get("dryRun") is True or args.get("dry-run") == "true"


def region_of(command: CliProcessCommand) -> str | None:
    """The ``--region`` override, for :meth:`AwsCredentialManager.get_client`."""
    region = (command.args or {}).get("region")
    return str(region) if region else None


def iso_date(value: Any) -> str | None:
    """ISO 8601 with milliseconds and ``Z`` (as JavaScript's ``toISOString``) of an SDK date: a ``datetime``, or a
    string such as Lambda's ``2024-01-15T10:00:00.000+0000``; an unparseable string as it is; ``None`` when unknown."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        moment = datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    elif isinstance(value, str):
        text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", value.strip()).replace("Z", "+00:00")
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return value
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def json_safe(value: Any) -> Any:
    """The SDK objects as JSON values (as Node's ``JSON.stringify`` writes them): dates as ISO strings with
    milliseconds and ``Z``, bytes as text, decimals as numbers."""
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(v) for v in value]
    if isinstance(value, (datetime, date)):
        return iso_date(value)
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def write_error(out: CliOutput, message: str) -> int:
    """Writes ``Error: <message>`` (error style); returns exit code 1."""
    out.error(f"Error: {message}")
    return 1


def with_progress(out: CliOutput, command: CliProcessCommand, label: str, call: Callable[[], T]) -> T:
    """Runs an AWS call under a progress ``label`` (done on success, failed before the error is written). Not for
    ``--output json`` and ``--output text``: they print exactly what they printed before (no progress line)."""
    progress = out.progress(label) if get_output_format(command) == "table" else None
    try:
        result = call()
    except BaseException:
        if progress is not None:
            progress.fail()
        raise
    if progress is not None:
        progress.done()
    return result


def yes_parameter(description: str) -> CliCommandParameterDescriptor:
    """The ``--yes`` (``-y``) parameter of a destructive command."""
    return CliCommandParameterDescriptor(name="yes", description=description, required=False, type="boolean", aliases=["y"])


async def confirm_destructive(command: CliProcessCommand, out: CliOutput, question: str) -> bool:
    """Asks ``question`` before a destructive action: ``--yes`` or ``-y`` answer yes without asking; not interactive
    without them the prompt raises (the framework writes "This command needs an answer ..." and exits 1)."""
    y = (command.args or {}).get("y")
    if y is True or y == "true":
        return True
    return await out.confirm(question, flag="yes")


def write_list(
    out: CliOutput,
    command: CliProcessCommand,
    *,
    raw: Any,
    rows: Sequence[Sequence[Any]],
    columns: Sequence[dict[str, Any]],
    text_rows: Sequence[Sequence[str]] | None = None,
    text_items: Sequence[str] | None = None,
    row_command: Sequence[str | None] | None = None,
) -> int:
    """Writes a list as ``--output`` asks: ``json`` the raw SDK objects (a json block, unchanged), ``text`` the old
    tab-separated rows (or the old list), otherwise the typed table."""
    fmt = get_output_format(command)
    if fmt == "json":
        out.json(json_safe(raw))
    elif fmt == "text" and text_rows is not None:
        out.text("\n".join("\t".join(row) for row in text_rows))
    elif fmt == "text" and text_items is not None:
        out.list(list(text_items))
    else:
        out.table([list(r) for r in rows], columns, row_command=list(row_command) if row_command is not None else None)
    return 0


def write_sub_commands(out: CliOutput, path: str, description: str, processors: Sequence[ICliCommandProcessor]) -> int:
    """A parent command run alone (``aws``, ``aws s3``, ...): a heading with its description and a table of its
    sub-commands (Command code, Description); a row opens the sub-command when it runs without a value."""
    out.heading(description, icon="server")
    out.table(
        [[p.command, p.description or ""] for p in processors],
        [col.code("Command"), col.text("Description")],
        row_command=[None if getattr(p, "value_required", None) else f"{path} {p.command}" for p in processors],
    )
    return 0


def format_bytes(num_bytes: int | float) -> str:
    """The old ``--output text`` size: ``0 B``, ``1.5 KB`` (one decimal, 1024 base)."""
    if not num_bytes:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    value = float(num_bytes)
    while value >= 1024 and i < len(units) - 1:
        value /= 1024
        i += 1
    return f"{value:.1f} {units[i]}"


#: EC2 instance states: running success; pending, stopping, shutting-down warning; stopped muted; terminated error.
EC2_STATE_TONES = {
    "running": "success", "pending": "warning", "stopping": "warning", "shutting-down": "warning",
    "stopped": "muted", "terminated": "error",
}
#: ECS cluster statuses: ACTIVE success; PROVISIONING, DEPROVISIONING warning; FAILED error; INACTIVE muted.
ECS_CLUSTER_TONES = {
    "ACTIVE": "success", "PROVISIONING": "warning", "DEPROVISIONING": "warning", "FAILED": "error", "INACTIVE": "muted",
}
#: ECS service statuses: ACTIVE success; DRAINING warning; INACTIVE muted.
ECS_SERVICE_TONES = {"ACTIVE": "success", "DRAINING": "warning", "INACTIVE": "muted"}
#: ECS task statuses: RUNNING success; the transitions warning; STOPPED muted.
ECS_TASK_TONES = {
    "RUNNING": "success", "PROVISIONING": "warning", "PENDING": "warning", "ACTIVATING": "warning",
    "DEACTIVATING": "warning", "STOPPING": "warning", "DEPROVISIONING": "warning", "STOPPED": "muted",
}
#: CloudWatch alarm states: OK success; ALARM error; INSUFFICIENT_DATA muted.
ALARM_STATE_TONES = {"OK": "success", "ALARM": "error", "INSUFFICIENT_DATA": "muted"}
#: DynamoDB table statuses.
DYNAMODB_TABLE_TONES = {
    "ACTIVE": "success", "CREATING": "warning", "UPDATING": "warning", "DELETING": "warning", "ARCHIVING": "warning",
    "INACCESSIBLE_ENCRYPTION_CREDENTIALS": "error", "ARCHIVED": "muted",
}

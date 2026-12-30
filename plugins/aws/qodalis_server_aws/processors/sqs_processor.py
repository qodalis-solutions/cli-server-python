from __future__ import annotations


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
    confirm_destructive,
    is_dry_run,
    region_of,
    with_progress,
    write_error,
    write_list,
    write_sub_commands,
    yes_parameter,
)


class _SqsListProcessor(CliCommandProcessor):
    """Lists all SQS queue URLs."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "list"

    @property
    def description(self) -> str:
        return "List SQS queues"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The queues: a table Name, URL."""
        client = self._credential_manager.get_client("sqs", region=region_of(command))
        try:
            response = with_progress(out, command, "Listing SQS queues ...", client.list_queues)
        except Exception as exc:
            return write_error(out, f"Failed to list SQS queues: {exc}")
        queue_urls = response.get("QueueUrls", [])
        if not queue_urls:
            out.info("No SQS queues found.")
            return 0
        return write_list(
            out, command,
            raw=queue_urls,
            text_items=queue_urls,
            rows=[[url.rstrip("/").rsplit("/", 1)[-1], url] for url in queue_urls],
            columns=[col.text("Name"), col.code("URL")],
        )


class _SqsSendProcessor(CliCommandProcessor):
    """Sends a message to an SQS queue."""
    destructive = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    required_permissions = [AWS_WRITE]

    @property
    def command(self) -> str:
        return "send"

    @property
    def description(self) -> str:
        return "Send a message to an SQS queue"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="message", description="Message body to send", required=True, type="string", aliases=["-m"]),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Sends a message to the queue (not destructive: no confirm)."""
        queue_url = get_positional_text(command)
        if not queue_url:
            return write_error(out, "Queue URL is required. Usage: sqs send <queue-url> --message <body>")
        message_body = command.args.get("message")
        if not message_body:
            return write_error(out, "--message is required. Usage: sqs send <queue-url> --message <body>")
        client = self._credential_manager.get_client("sqs", region=region_of(command))
        try:
            response = with_progress(out, command, "Sending the message ...",
                                     lambda: client.send_message(QueueUrl=queue_url, MessageBody=str(message_body)))
        except Exception as exc:
            return write_error(out, f"Failed to send message: {exc}")
        out.success(f"Message sent successfully. MessageId: {response.get('MessageId', '(unknown)')}")
        return 0


class _SqsReceiveProcessor(CliCommandProcessor):
    """Receives messages from an SQS queue."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "receive"

    @property
    def description(self) -> str:
        return "Receive messages from an SQS queue"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="max", description="Maximum number of messages to receive (default: 1)", required=False, type="number", aliases=["-n"], default_value="1"),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json)", required=False, type="string", aliases=["-o"], default_value="table"),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The received messages: a table Message ID, Body (``--output json`` the messages as before)."""
        queue_url = get_positional_text(command)
        if not queue_url:
            return write_error(out, "Queue URL is required. Usage: sqs receive <queue-url>")
        try:
            max_messages = int(command.args.get("max", 1))
        except (ValueError, TypeError):
            max_messages = 1
        client = self._credential_manager.get_client("sqs", region=region_of(command))
        try:
            response = with_progress(out, command, "Receiving messages ...",
                                     lambda: client.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=max_messages))
        except Exception as exc:
            return write_error(out, f"Failed to receive messages: {exc}")
        messages = response.get("Messages", [])
        if not messages:
            out.info("No messages available in the queue.")
            return 0
        return write_list(
            out, command,
            raw=messages,
            text_rows=[[str(m.get("MessageId", "")), str(m.get("Body", ""))] for m in messages],
            rows=[[m.get("MessageId"), m.get("Body")] for m in messages],
            columns=[col.code("Message ID"), col.text("Body")],
        )


class _SqsPurgeProcessor(CliCommandProcessor):
    """Purges all messages from an SQS queue."""
    destructive = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    required_permissions = [AWS_WRITE]

    @property
    def command(self) -> str:
        return "purge"

    @property
    def description(self) -> str:
        return "Purge all messages from an SQS queue"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="dry-run", description="Show what would be purged without actually purging", required=False, type="boolean", aliases=["--dry-run"]),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            yes_parameter("Purge the queue without asking"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Purges the queue after a confirm (``--yes`` skips it); ``--dry-run`` previews it."""
        queue_url = get_positional_text(command)
        if not queue_url:
            return write_error(out, "Queue URL is required. Usage: sqs purge <queue-url>")
        if is_dry_run(command):
            out.warning(f"[dry-run] Would purge all messages from queue: {queue_url}")
            return 0
        if not await confirm_destructive(command, out, f"Purge all messages from {queue_url}?"):
            out.info("Not purged.")
            return 0
        client = self._credential_manager.get_client("sqs", region=region_of(command))
        try:
            with_progress(out, command, f"Purging {queue_url} ...", lambda: client.purge_queue(QueueUrl=queue_url))
        except Exception as exc:
            return write_error(out, f"Failed to purge queue: {exc}")
        out.success(f"Queue purged successfully: {queue_url}")
        return 0


class AwsSqsProcessor(CliCommandProcessor):
    """Parent processor for SQS sub-commands (list, send, receive, purge)."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._sub_processors: list[ICliCommandProcessor] = [
            _SqsListProcessor(credential_manager),
            _SqsSendProcessor(credential_manager),
            _SqsReceiveProcessor(credential_manager),
            _SqsPurgeProcessor(credential_manager),
        ]

    @property
    def command(self) -> str:
        return "sqs"

    @property
    def description(self) -> str:
        return "AWS SQS operations — list, send, receive, purge"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        """Returns sub-processors for SQS operations."""
        return self._sub_processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return write_sub_commands(out, "aws sqs", self.description, self._sub_processors)

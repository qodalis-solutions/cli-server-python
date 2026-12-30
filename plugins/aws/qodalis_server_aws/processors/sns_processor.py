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

from ..permissions import AWS_WRITE
from ..services.aws_credential_manager import AwsCredentialManager
from ..utils.output_helpers import (
    region_of,
    with_progress,
    write_error,
    write_list,
    write_sub_commands,
)


class _SnsTopicsProcessor(CliCommandProcessor):
    """Lists all SNS topics."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "topics"

    @property
    def description(self) -> str:
        return "List SNS topics"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The topics: a table Name, Topic ARN; rows open ``aws sns subscriptions <arn>``."""
        client = self._credential_manager.get_client("sns", region=region_of(command))
        try:
            response = with_progress(out, command, "Listing SNS topics ...", client.list_topics)
        except Exception as exc:
            return write_error(out, f"Failed to list SNS topics: {exc}")
        topics = response.get("Topics", [])
        if not topics:
            out.info("No SNS topics found.")
            return 0
        arns = [t.get("TopicArn") for t in topics]
        return write_list(
            out, command,
            raw=topics,
            text_items=[a if a is not None else "(unknown)" for a in arns],
            rows=[[a.rsplit(":", 1)[-1] if a else None, a] for a in arns],
            columns=[col.text("Name"), col.code("Topic ARN")],
            row_command=[f"aws sns subscriptions {a}" if a else None for a in arns],
        )


class _SnsPublishProcessor(CliCommandProcessor):
    """Publishes a message to an SNS topic."""
    destructive = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    required_permissions = [AWS_WRITE]

    @property
    def command(self) -> str:
        return "publish"

    @property
    def description(self) -> str:
        return "Publish a message to an SNS topic"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="message", description="Message to publish", required=True, type="string", aliases=["-m"]),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Publishes a message to the topic (not destructive: no confirm)."""
        topic_arn = get_positional_text(command)
        if not topic_arn:
            return write_error(out, "Topic ARN is required. Usage: sns publish <topic-arn> --message <message>")
        message = command.args.get("message")
        if not message:
            return write_error(out, "--message is required. Usage: sns publish <topic-arn> --message <message>")
        client = self._credential_manager.get_client("sns", region=region_of(command))
        try:
            response = with_progress(out, command, f"Publishing to {topic_arn} ...",
                                     lambda: client.publish(TopicArn=topic_arn, Message=str(message)))
        except Exception as exc:
            return write_error(out, f"Failed to publish message: {exc}")
        out.success(f"Message published successfully. MessageId: {response.get('MessageId', '(unknown)')}")
        return 0


class _SnsSubscriptionsProcessor(CliCommandProcessor):
    """Lists SNS subscriptions, optionally filtered by topic ARN."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "subscriptions"

    @property
    def description(self) -> str:
        return "List SNS subscriptions (optionally filtered by topic ARN)"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The subscriptions (of a topic, or all): a typed table."""
        topic_arn = get_positional_text(command) or None
        client = self._credential_manager.get_client("sns", region=region_of(command))

        def call() -> Any:
            if topic_arn:
                return client.list_subscriptions_by_topic(TopicArn=topic_arn)
            return client.list_subscriptions()

        try:
            response = with_progress(out, command, "Listing SNS subscriptions ...", call)
        except Exception as exc:
            return write_error(out, f"Failed to list SNS subscriptions: {exc}")
        subscriptions = response.get("Subscriptions", [])
        if not subscriptions:
            out.info("No SNS subscriptions found.")
            return 0
        return write_list(
            out, command,
            raw=subscriptions,
            text_rows=[
                [sub.get("SubscriptionArn", "(unknown)"), sub.get("Protocol", "(unknown)"), sub.get("Endpoint", "(unknown)"),
                 sub.get("TopicArn", "(unknown)")]
                for sub in subscriptions
            ],
            rows=[[sub.get("SubscriptionArn"), sub.get("Protocol"), sub.get("Endpoint"), sub.get("TopicArn")]
                  for sub in subscriptions],
            columns=[col.code("Subscription ARN"), col.text("Protocol"), col.text("Endpoint"), col.code("Topic ARN")],
        )


class AwsSnsProcessor(CliCommandProcessor):
    """Parent processor for SNS sub-commands (topics, publish, subscriptions)."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._sub_processors: list[ICliCommandProcessor] = [
            _SnsTopicsProcessor(credential_manager),
            _SnsPublishProcessor(credential_manager),
            _SnsSubscriptionsProcessor(credential_manager),
        ]

    @property
    def command(self) -> str:
        return "sns"

    @property
    def description(self) -> str:
        return "AWS SNS operations — topics, publish, subscriptions"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        """Returns sub-processors for SNS operations."""
        return self._sub_processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return write_sub_commands(out, "aws sns", self.description, self._sub_processors)

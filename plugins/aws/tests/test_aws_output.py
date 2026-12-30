"""The aws commands on output v2 (``handle_output``): blocks, ``--output json|text``, progress, errors, confirms."""

from __future__ import annotations

import asyncio
import io
from datetime import datetime, timezone
from typing import Any

import pytest

from qodalis_server_abstractions import (
    CliCollectingOutput,
    CliProcessCommand,
    CliPromptUnavailableError,
    CliStreamingOutput,
)

from qodalis_server_aws import AwsModule
from qodalis_server_aws.processors.aws_command_processor import (
    _AwsConfigureGetProcessor,
    _AwsConfigureProfilesProcessor,
    _AwsConfigureSetProcessor,
    _AwsStatusProcessor,
)
from qodalis_server_aws.processors.cloudwatch_processor import (
    _CloudWatchAlarmsProcessor,
    _CloudWatchLogsProcessor,
    _CloudWatchMetricsProcessor,
)
from qodalis_server_aws.processors.dynamodb_processor import (
    _DynamoDbDescribeProcessor,
    _DynamoDbQueryProcessor,
    _DynamoDbScanProcessor,
    _DynamoDbTablesProcessor,
)
from qodalis_server_aws.processors.ec2_processor import (
    _Ec2DescribeProcessor,
    _Ec2ListProcessor,
    _Ec2RebootProcessor,
    _Ec2SgListProcessor,
    _Ec2StartProcessor,
    _Ec2StopProcessor,
)
from qodalis_server_aws.processors.ecs_processor import _EcsClustersProcessor, _EcsServicesProcessor, _EcsTasksProcessor
from qodalis_server_aws.processors.iam_processor import _IamPoliciesProcessor, _IamRolesProcessor, _IamUsersProcessor
from qodalis_server_aws.processors.lambda_processor import (
    _LambdaInvokeProcessor,
    _LambdaListProcessor,
    _LambdaLogsProcessor,
)
from qodalis_server_aws.processors.s3_processor import (
    _S3CpProcessor,
    _S3LsProcessor,
    _S3MbProcessor,
    _S3PresignProcessor,
    _S3RbProcessor,
    _S3RmProcessor,
)
from qodalis_server_aws.processors.sns_processor import (
    _SnsPublishProcessor,
    _SnsSubscriptionsProcessor,
    _SnsTopicsProcessor,
)
from qodalis_server_aws.processors.sqs_processor import (
    _SqsListProcessor,
    _SqsPurgeProcessor,
    _SqsReceiveProcessor,
    _SqsSendProcessor,
)
from qodalis_server_aws.services.aws_config_service import AwsConfigService
from qodalis_server_aws.utils.output_helpers import iso_date, json_safe

T0 = datetime(2026, 11, 25, 10, 4, 5, 123000, tzinfo=timezone.utc)
T0_ISO = "2026-11-25T10:04:05.123Z"


class FakeClient:
    """A boto3 client stand-in: each method returns its canned answer (or raises it) and records its call."""

    def __init__(self, **answers: Any) -> None:
        self.answers = answers
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
        if name not in self.answers:
            raise AttributeError(name)

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, kwargs))
            answer = self.answers[name]
            if isinstance(answer, Exception):
                raise answer
            return answer(**kwargs) if callable(answer) else answer

        return call


class FakeManager:
    def __init__(self, client: Any) -> None:
        self.client = client
        self.requested: list[tuple[str, str | None]] = []

    def get_client(self, service: str, region: str | None = None) -> Any:
        self.requested.append((service, region))
        return self.client

    def clear_cache(self) -> None:
        pass


def cmd(value: str | None = None, **args: Any) -> CliProcessCommand:
    return CliProcessCommand(command="aws", value=value, args=args)


async def run(processor: Any, command: CliProcessCommand, version: int = 2) -> tuple[int, list[dict[str, Any]]]:
    out = CliCollectingOutput(version=version, args=command.args)
    code = await processor.handle_output(command, out)
    return (0 if code is None else code), out.blocks


async def run_interactive(processor: Any, command: CliProcessCommand, answer: dict[str, Any]) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]]]:
    asked: list[dict[str, Any]] = []
    sent: list[dict[str, Any]] = []

    async def handler(prompt: dict[str, Any]) -> dict[str, Any]:
        asked.append(prompt)
        return answer

    out = CliStreamingOutput(sent.append, interactive=True, args=command.args, prompt_handler=handler)
    code = await processor.handle_output(command, out)
    return (0 if code is None else code), sent, asked


def progress(label: str, tone: str | None = None) -> dict[str, Any]:
    block = {"type": "progress", "id": "progress-1", "label": label, "done": True}
    if tone:
        block["tone"] = tone
    return block


def find(blocks: list[dict[str, Any]], type: str) -> dict[str, Any]:
    return next(b for b in blocks if b["type"] == type)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def test_iso_date_and_json_safe() -> None:
    assert iso_date(T0) == T0_ISO
    assert iso_date("2024-01-15T10:00:00.000+0000") == "2024-01-15T10:00:00.000Z"
    assert iso_date("not a date") == "not a date"
    assert iso_date(None) is None
    assert iso_date(1764065045123) == "2025-11-25T10:04:05.123Z"
    assert json_safe({"a": [T0, b"x"], "b": 1}) == {"a": [T0_ISO, "x"], "b": 1}


# ---------------------------------------------------------------------------
# parents
# ---------------------------------------------------------------------------


async def test_aws_alone_lists_its_sub_commands() -> None:
    root = AwsModule().processors[0]
    code, blocks = await run(root, cmd())
    assert code == 0
    assert blocks[0] == {"type": "heading", "text": "AWS cloud resource management", "icon": "server"}
    table = blocks[1]
    assert table["headers"] == ["Command", "Description"]
    assert [c["type"] for c in table["columns"]] == ["code", "text"]
    assert [r[0] for r in table["rows"]] == [
        "configure", "status", "s3", "ec2", "lambda", "cloudwatch", "sns", "sqs", "ecs", "dynamodb", "iam",
    ]
    assert table["rowCommands"][0] == "aws configure"


async def test_a_parent_alone_lists_its_sub_commands_with_row_commands() -> None:
    root = AwsModule().processors[0]
    s3 = next(p for p in root.processors if p.command == "s3")
    _, blocks = await run(s3, cmd())
    assert blocks[0]["text"] == "Amazon S3 operations — list, copy, remove objects and buckets"
    assert blocks[1]["rowCommands"] == ["aws s3 ls", None, None, None, None, None]
    ec2 = next(p for p in root.processors if p.command == "ec2")
    sg = next(p for p in ec2.processors if p.command == "sg")
    _, blocks = await run(sg, cmd())
    assert blocks[1]["rowCommands"] == ["aws ec2 sg list"]


# ---------------------------------------------------------------------------
# configure, status
# ---------------------------------------------------------------------------


async def test_configure_set_and_its_errors(tmp_path: Any, monkeypatch: Any) -> None:
    service = AwsConfigService()
    processor = _AwsConfigureSetProcessor(service, FakeManager(None))  # type: ignore[arg-type]
    code, blocks = await run(processor, cmd(region="eu-north-1"))
    assert code == 0
    assert blocks == [
        {"type": "text", "value": "AWS configuration updated.", "style": "success"},
        {"type": "actions", "items": [{"label": "Test the connection", "command": "aws status"}]},
    ]
    code, blocks = await run(processor, cmd(key="AKIA"))
    assert (code, blocks) == (1, [{"type": "text", "value": "Error: Both --key and --secret must be provided together.", "style": "error"}])
    code, blocks = await run(processor, cmd())
    assert code == 1
    assert blocks[0]["value"] == "Error: Provide at least one of --key/--secret, --region, or --profile."


async def test_configure_get_masks_secrets() -> None:
    service = AwsConfigService()
    service.set_credentials("AKIAABCDEFGHIJKL", "secret")
    service.set_region("eu-north-1")
    code, blocks = await run(_AwsConfigureGetProcessor(service), cmd())
    assert code == 0
    entries = {e["key"]: e["value"] for e in blocks[0]["entries"]}
    assert entries["Secret Access Key"] == "****"
    assert entries["Region"] == "eu-north-1"
    assert "secret" not in str(blocks) and "ABCDEFG" not in str(blocks)


async def test_configure_profiles(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    code, blocks = await run(_AwsConfigureProfilesProcessor(), cmd())
    assert (code, blocks) == (0, [{"type": "text", "value": "No AWS profiles found in ~/.aws/credentials or ~/.aws/config.", "style": "info"}])
    (tmp_path / ".aws").mkdir()
    (tmp_path / ".aws" / "credentials").write_text("[default]\n[work]\n")
    (tmp_path / ".aws" / "config").write_text("[profile dev]\n[default]\n")
    _, blocks = await run(_AwsConfigureProfilesProcessor(), cmd())
    assert blocks[0]["headers"] == ["Profile"]
    assert blocks[0]["rows"] == [["default"], ["dev"], ["work"]]


async def test_status_progress_and_identity() -> None:
    client = FakeClient(get_caller_identity={"Account": "123", "Arn": "arn:aws:iam::123:user/a"})
    code, blocks = await run(_AwsStatusProcessor(FakeManager(client)), cmd())  # type: ignore[arg-type]
    assert code == 0
    assert blocks[0] == progress("Checking the AWS connection ...")
    assert blocks[1] == {"type": "text", "value": "AWS connection successful.", "style": "success"}
    assert blocks[2]["entries"] == [
        {"key": "Account", "value": "123"}, {"key": "Arn", "value": "arn:aws:iam::123:user/a"},
        {"key": "UserId", "value": "(unknown)"},
    ]


async def test_status_errors() -> None:
    client = FakeClient(get_caller_identity=RuntimeError("Unable to locate credentials"))
    code, blocks = await run(_AwsStatusProcessor(FakeManager(client)), cmd())  # type: ignore[arg-type]
    assert code == 1
    assert blocks[0] == progress("Checking the AWS connection ...", "error")
    assert blocks[1]["value"].startswith("Error: No AWS credentials configured.")
    client = FakeClient(get_caller_identity=RuntimeError("boom"))
    _, blocks = await run(_AwsStatusProcessor(FakeManager(client)), cmd())  # type: ignore[arg-type]
    assert blocks[1] == {"type": "text", "value": "Error: AWS status check failed: boom", "style": "error"}


# ---------------------------------------------------------------------------
# s3
# ---------------------------------------------------------------------------


class FakePaginator:
    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self.pages = pages

    def paginate(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.pages


async def test_s3_ls_buckets_in_every_format() -> None:
    buckets = [{"Name": "reports", "CreationDate": T0}]
    manager = FakeManager(FakeClient(list_buckets={"Buckets": buckets}))
    code, blocks = await run(_S3LsProcessor(manager), cmd(region="eu-north-1"))  # type: ignore[arg-type]
    assert code == 0
    assert manager.requested == [("s3", "eu-north-1")]
    assert blocks[0] == progress("Listing buckets ...")
    assert blocks[1]["headers"] == ["Name", "Created"]
    assert blocks[1]["columns"] == [
        {"key": "name", "title": "Name", "type": "text"}, {"key": "created", "title": "Created", "type": "datetime"},
    ]
    assert blocks[1]["rows"] == [["reports", T0_ISO]]
    assert blocks[1]["rowCommands"] == ["aws s3 ls s3://reports"]

    _, blocks = await run(_S3LsProcessor(manager), cmd(output="json"))  # type: ignore[arg-type]
    assert blocks == [{"type": "json", "value": [{"Name": "reports", "CreationDate": T0_ISO}]}]
    _, blocks = await run(_S3LsProcessor(manager), cmd(output="text"))  # type: ignore[arg-type]
    assert blocks == [{"type": "list", "items": ["2026-11-25  reports"]}]


async def test_s3_ls_objects_and_empty_and_errors() -> None:
    objects = [{"Key": "a.csv", "Size": 1536, "LastModified": T0}]
    class C(FakeClient):
        def get_paginator(self, name: str) -> FakePaginator:
            return FakePaginator([{"Contents": objects}])

    manager = FakeManager(C())
    _, blocks = await run(_S3LsProcessor(manager), cmd("s3://reports/2026"))  # type: ignore[arg-type]
    assert blocks[0] == progress("Listing objects in s3://reports/2026 ...")
    assert [c["type"] for c in blocks[1]["columns"]] == ["datetime", "bytes", "text"]
    assert blocks[1]["rows"] == [[T0_ISO, 1536, "a.csv"]]
    assert blocks[1]["rowCommands"] == ["aws s3 presign s3://reports/a.csv"]
    _, blocks = await run(_S3LsProcessor(manager), cmd("s3://reports/2026", output="text"))  # type: ignore[arg-type]
    assert blocks == [{"type": "text", "value": "2026-11-25 10:04:05\t1.5 KB\ta.csv"}]

    class Empty(FakeClient):
        def get_paginator(self, name: str) -> FakePaginator:
            return FakePaginator([{}])

    _, blocks = await run(_S3LsProcessor(FakeManager(Empty())), cmd("s3://reports"))  # type: ignore[arg-type]
    assert blocks[-1] == {"type": "text", "value": "No objects found in s3://reports/", "style": "info"}
    _, blocks = await run(_S3LsProcessor(FakeManager(FakeClient(list_buckets={"Buckets": []}))), cmd())  # type: ignore[arg-type]
    assert blocks[-1] == {"type": "text", "value": "No buckets found.", "style": "info"}

    code, blocks = await run(_S3LsProcessor(manager), cmd("reports"))  # type: ignore[arg-type]
    assert (code, blocks) == (1, [{"type": "text", "value": 'Error: Invalid S3 URI: "reports". Expected format: s3://bucket[/prefix]', "style": "error"}])
    code, blocks = await run(_S3LsProcessor(FakeManager(FakeClient(list_buckets=RuntimeError("denied")))), cmd())  # type: ignore[arg-type]
    assert code == 1
    assert blocks == [progress("Listing buckets ...", "error"),
                      {"type": "text", "value": "Error: Failed to list buckets: denied", "style": "error"}]


async def test_s3_ls_v1_plain_starts_with_the_progress_label() -> None:
    manager = FakeManager(FakeClient(list_buckets={"Buckets": [{"Name": "reports", "CreationDate": T0}]}))
    _, blocks = await run(_S3LsProcessor(manager), cmd(), version=1)  # type: ignore[arg-type]
    assert blocks[0] == {"type": "text", "value": "Listing buckets ...", "style": "success"}


async def test_s3_cp_mb_presign() -> None:
    client = FakeClient(copy_object={}, create_bucket={}, generate_presigned_url="https://signed")
    manager = FakeManager(client)
    code, blocks = await run(_S3CpProcessor(manager), cmd("s3://a/x", dest="s3://b/y"))  # type: ignore[arg-type]
    assert code == 0
    assert blocks == [progress("Copying s3://a/x to s3://b/y ..."),
                      {"type": "text", "value": "Copied s3://a/x to s3://b/y", "style": "success"}]
    assert client.calls[0] == ("copy_object", {"Bucket": "b", "Key": "y", "CopySource": {"Bucket": "a", "Key": "x"}})
    code, blocks = await run(_S3CpProcessor(manager), cmd("s3://a/x"))  # type: ignore[arg-type]
    assert (code, blocks[0]["value"]) == (1, "Error: Destination is required. Use --dest <s3://bucket/key>.")

    _, blocks = await run(_S3MbProcessor(manager), cmd("new-bucket"))  # type: ignore[arg-type]
    assert blocks == [
        progress("Creating bucket new-bucket ..."),
        {"type": "text", "value": 'Bucket "new-bucket" created successfully.', "style": "success"},
        {"type": "actions", "items": [{"label": "List", "command": "aws s3 ls s3://new-bucket"}]},
    ]

    _, blocks = await run(_S3PresignProcessor(manager), cmd("s3://a/x", expires="60"))  # type: ignore[arg-type]
    assert blocks == [{"type": "text", "value": "https://signed"},
                      {"type": "text", "value": "Expires in 60 seconds.", "style": "info"}]
    code, blocks = await run(_S3PresignProcessor(manager), cmd("s3://a/x", expires="0"))  # type: ignore[arg-type]
    assert (code, blocks[0]["value"]) == (1, "Error: --expires must be a positive number of seconds.")


@pytest.mark.parametrize(
    "processor_cls, value, client_answers, question, declined, done",
    [
        (_S3RmProcessor, "s3://a/x", {"delete_object": {}}, "Delete s3://a/x?", "Not deleted.", "Deleted s3://a/x"),
        (_S3RbProcessor, "old", {"delete_bucket": {}}, "Delete bucket old?", "Not deleted.", 'Bucket "old" deleted successfully.'),
        (_Ec2StopProcessor, "i-1", {"stop_instances": {}}, "Stop instance i-1?", "Not stopped.", "Stopping instance i-1... done"),
        (_SqsPurgeProcessor, "https://q/1/jobs", {"purge_queue": {}}, "Purge all messages from https://q/1/jobs?", "Not purged.",
         "Queue purged successfully: https://q/1/jobs"),
    ],
)
async def test_destructive_commands_confirm(processor_cls: Any, value: str, client_answers: dict[str, Any], question: str,
                                           declined: str, done: str) -> None:
    # declined
    client = FakeClient(**client_answers)
    code, sent, asked = await run_interactive(processor_cls(FakeManager(client)), cmd(value), {"value": False})
    assert code == 0
    assert asked == [{"id": "p1", "kind": "confirm", "message": question}]
    assert sent == [{"type": "text", "value": declined, "style": "info"}]
    assert client.calls == []
    # cancelled
    code, sent, _ = await run_interactive(processor_cls(FakeManager(client)), cmd(value), {"cancelled": True})
    assert (code, sent[-1]["value"], client.calls) == (0, declined, [])
    # answered yes
    code, sent, _ = await run_interactive(processor_cls(FakeManager(client)), cmd(value), {"value": True})
    assert code == 0
    assert sent[-1] == {"type": "text", "value": done, "style": "success"}
    assert len(client.calls) == 1
    # --yes and -y: no prompt
    for args in ({"yes": True}, {"y": True}, {"y": "true"}):
        client = FakeClient(**client_answers)
        code, blocks = await run(processor_cls(FakeManager(client)), cmd(value, **args))
        assert code == 0
        assert blocks[-1] == {"type": "text", "value": done, "style": "success"}
        assert len(client.calls) == 1
    # not interactive without --yes: the framework's error, nothing done
    client = FakeClient(**client_answers)
    with pytest.raises(CliPromptUnavailableError) as info:
        await run(processor_cls(FakeManager(client)), cmd(value))
    assert str(info.value) == f"This command needs an answer ({question}). Run it in an interactive terminal, or pass --yes"
    assert client.calls == []
    # --dry-run: no prompt, no call
    code, blocks = await run(processor_cls(FakeManager(client)), cmd(value, **{"dry-run": True}))
    assert code == 0
    assert blocks[0]["style"] == "warning"
    assert client.calls == []


async def test_destructive_commands_have_a_yes_parameter() -> None:
    for cls in (_S3RmProcessor, _S3RbProcessor, _Ec2StopProcessor, _SqsPurgeProcessor):
        yes = next(p for p in cls(FakeManager(None)).parameters if p.name == "yes")  # type: ignore[arg-type]
        assert yes.type == "boolean" and yes.aliases == ["y"]


async def test_s3_rm_errors() -> None:
    code, blocks = await run(_S3RmProcessor(FakeManager(None)), cmd())  # type: ignore[arg-type]
    assert (code, blocks[0]["value"]) == (1, "Error: S3 URI is required. Usage: s3 rm <s3://bucket/key>")
    client = FakeClient(delete_object=RuntimeError("denied"))
    code, blocks = await run(_S3RmProcessor(FakeManager(client)), cmd("s3://a/x", yes=True))  # type: ignore[arg-type]
    assert code == 1
    assert blocks == [progress("Deleting s3://a/x ...", "error"),
                      {"type": "text", "value": "Error: Failed to delete object: denied", "style": "error"}]


# ---------------------------------------------------------------------------
# ec2
# ---------------------------------------------------------------------------

INSTANCE = {
    "InstanceId": "i-1", "InstanceType": "t3.micro", "State": {"Name": "running"}, "PublicIpAddress": "1.2.3.4",
    "PrivateIpAddress": "10.0.0.1", "Placement": {"AvailabilityZone": "eu-north-1a"}, "LaunchTime": T0,
    "Tags": [{"Key": "Name", "Value": "web"}], "SecurityGroups": [{"GroupId": "sg-1", "GroupName": "default"}],
}


async def test_ec2_list() -> None:
    manager = FakeManager(FakeClient(describe_instances={"Reservations": [{"Instances": [INSTANCE, {"InstanceId": "i-2"}]}]}))
    _, blocks = await run(_Ec2ListProcessor(manager), cmd())  # type: ignore[arg-type]
    table = blocks[1]
    assert blocks[0] == progress("Listing instances ...")
    assert table["headers"] == ["Instance ID", "Name", "State", "Type", "Public IP"]
    assert table["columns"][2] == {"key": "state", "title": "State", "type": "status", "tones": {
        "running": "success", "pending": "warning", "stopping": "warning", "shutting-down": "warning",
        "stopped": "muted", "terminated": "error"}}
    assert table["rows"] == [["i-1", "web", "running", "t3.micro", "1.2.3.4"], ["i-2", None, None, None, None]]
    assert table["rowCommands"] == ["aws ec2 describe i-1", "aws ec2 describe i-2"]
    _, blocks = await run(_Ec2ListProcessor(manager), cmd(output="text"))  # type: ignore[arg-type]
    assert blocks[0]["value"] == "i-1\tweb\trunning\tt3.micro\t1.2.3.4\ni-2\t(none)\t(unknown)\t(unknown)\t(none)"
    _, blocks = await run(_Ec2ListProcessor(FakeManager(FakeClient(describe_instances={"Reservations": []}))), cmd())  # type: ignore[arg-type]
    assert blocks[-1] == {"type": "text", "value": "No instances found.", "style": "info"}


async def test_ec2_describe() -> None:
    manager = FakeManager(FakeClient(describe_instances={"Reservations": [{"Instances": [INSTANCE]}]}))
    code, blocks = await run(_Ec2DescribeProcessor(manager), cmd("i-1"))  # type: ignore[arg-type]
    assert code == 0
    assert blocks[0] == progress("Describing instance i-1 ...")
    assert blocks[1] == {"type": "heading", "text": "web", "icon": "server"}
    entries = {e["key"]: e for e in blocks[2]["entries"]}
    assert entries["State"]["type"] == "status" and entries["State"]["value"] == "running"
    assert entries["Launch Time"] == {"key": "Launch Time", "value": T0_ISO, "type": "datetime"}
    assert entries["Security Groups"]["value"] == "sg-1 (default)"
    assert blocks[3]["items"] == [
        {"label": "Stop", "command": "aws ec2 stop i-1", "tone": "error"},
        {"label": "Reboot", "command": "aws ec2 reboot i-1"},
    ]
    stopped = {**INSTANCE, "State": {"Name": "stopped"}}
    manager = FakeManager(FakeClient(describe_instances={"Reservations": [{"Instances": [stopped]}]}))
    _, blocks = await run(_Ec2DescribeProcessor(manager), cmd("i-1"))  # type: ignore[arg-type]
    assert blocks[-1]["items"] == [{"label": "Start", "command": "aws ec2 start i-1"}]
    manager = FakeManager(FakeClient(describe_instances={"Reservations": []}))
    code, blocks = await run(_Ec2DescribeProcessor(manager), cmd("i-9"))  # type: ignore[arg-type]
    assert (code, blocks[-1]["value"]) == (1, 'Error: Instance "i-9" not found.')


async def test_ec2_start_reboot_sg() -> None:
    manager = FakeManager(FakeClient(start_instances={}, reboot_instances={}, describe_security_groups={
        "SecurityGroups": [{"GroupId": "sg-1", "GroupName": "default", "VpcId": "vpc-1", "Description": "d"}]}))
    _, blocks = await run(_Ec2StartProcessor(manager), cmd("i-1"))  # type: ignore[arg-type]
    assert blocks == [progress("Starting instance i-1 ..."),
                      {"type": "text", "value": "Starting instance i-1... done", "style": "success"}]
    _, blocks = await run(_Ec2RebootProcessor(manager), cmd("i-1", **{"dry-run": True}))  # type: ignore[arg-type]
    assert blocks == [{"type": "text", "value": "[DRY RUN] Would reboot instance i-1", "style": "warning"}]
    _, blocks = await run(_Ec2RebootProcessor(manager), cmd("i-1"))  # type: ignore[arg-type]
    assert blocks[-1]["value"] == "Rebooting instance i-1... done"
    _, blocks = await run(_Ec2SgListProcessor(manager), cmd())  # type: ignore[arg-type]
    assert blocks[1]["headers"] == ["Group ID", "Group Name", "VPC ID", "Description"]
    assert [c["type"] for c in blocks[1]["columns"]] == ["code", "text", "code", "text"]


# ---------------------------------------------------------------------------
# lambda
# ---------------------------------------------------------------------------


async def test_lambda_list_invoke_logs() -> None:
    fn = {"FunctionName": "resize", "Runtime": "python3.12", "MemorySize": 128, "LastModified": "2024-01-15T10:00:00.000+0000"}
    client = FakeClient(
        list_functions={"Functions": [fn]},
        invoke={"StatusCode": 200, "Payload": io.BytesIO(b'{"ok": true}')},
        filter_log_events={"events": [{"timestamp": 1764065045123, "message": "hello  \n"}]},
    )
    manager = FakeManager(client)
    _, blocks = await run(_LambdaListProcessor(manager), cmd())  # type: ignore[arg-type]
    assert blocks[1]["headers"] == ["Name", "Runtime", "Memory", "Last Modified"]
    assert blocks[1]["rows"] == [["resize", "python3.12", 134217728, "2024-01-15T10:00:00.000Z"]]
    assert blocks[1]["rowCommands"] == ["aws lambda logs resize"]
    _, blocks = await run(_LambdaListProcessor(manager), cmd(), version=1)  # type: ignore[arg-type]
    assert blocks[1] == {"type": "table", "headers": ["Name", "Runtime", "Memory", "Last Modified"],
                         "rows": [["resize", "python3.12", "128.0 MB", "2024-01-15T10:00:00.000Z"]]}

    _, blocks = await run(_LambdaInvokeProcessor(manager), cmd("resize", payload='{"a":1}'))  # type: ignore[arg-type]
    assert blocks == [progress("Invoking resize ..."),
                      {"type": "json", "value": {"StatusCode": 200, "ExecutedVersion": "(unknown)", "Result": {"ok": True}}}]
    assert client.calls[-1] == ("invoke", {"FunctionName": "resize", "Payload": b'{"a":1}'})
    client.answers["invoke"] = {"StatusCode": 200, "FunctionError": "Unhandled", "Payload": io.BytesIO(b"oops")}
    code, blocks = await run(_LambdaInvokeProcessor(manager), cmd("resize"))  # type: ignore[arg-type]
    assert (code, blocks[-1]["value"]) == (1, "Error: Function error (Unhandled): oops")

    _, blocks = await run(_LambdaLogsProcessor(manager), cmd("resize"))  # type: ignore[arg-type]
    assert blocks[0] == progress("Fetching logs from /aws/lambda/resize ...")
    assert blocks[1]["rows"] == [["2025-11-25T10:04:05.123Z", "hello"]]
    code, blocks = await run(_LambdaLogsProcessor(manager), cmd("resize", limit="0"))  # type: ignore[arg-type]
    assert (code, blocks[0]["value"]) == (1, "Error: --limit must be a positive number.")


# ---------------------------------------------------------------------------
# cloudwatch, sns, sqs
# ---------------------------------------------------------------------------


async def test_cloudwatch_commands() -> None:
    client = FakeClient(
        describe_alarms={"MetricAlarms": [{"AlarmName": "cpu", "StateValue": "ALARM", "MetricName": "CPU", "Namespace": "AWS/EC2"}]},
        filter_log_events={"events": []},
        list_metrics={"Metrics": [{"MetricName": "CPU", "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}]}]},
    )
    manager = FakeManager(client)
    _, blocks = await run(_CloudWatchAlarmsProcessor(manager), cmd())  # type: ignore[arg-type]
    assert blocks[1]["columns"][1]["tones"] == {"OK": "success", "ALARM": "error", "INSUFFICIENT_DATA": "muted"}
    assert blocks[1]["rowCommands"] == ["aws cloudwatch metrics AWS/EC2"]
    _, blocks = await run(_CloudWatchLogsProcessor(manager), cmd("/app"))  # type: ignore[arg-type]
    assert blocks == [progress("Fetching log events from /app ..."), {"type": "text", "value": "No log events found.", "style": "info"}]
    _, blocks = await run(_CloudWatchMetricsProcessor(manager), cmd("AWS/EC2"))  # type: ignore[arg-type]
    assert blocks[1]["headers"] == ["Metric", "Dimensions"]
    assert blocks[1]["rows"] == [["CPU", ["InstanceId=i-1"]]]
    _, blocks = await run(_CloudWatchMetricsProcessor(manager), cmd("AWS/EC2", output="text"))  # type: ignore[arg-type]
    assert blocks == [{"type": "text", "value": "CPU\tInstanceId=i-1"}]


async def test_sns_commands() -> None:
    arn = "arn:aws:sns:eu-north-1:123:orders"
    client = FakeClient(
        list_topics={"Topics": [{"TopicArn": arn}]},
        publish={"MessageId": "m-1"},
        list_subscriptions={"Subscriptions": []},
    )
    manager = FakeManager(client)
    _, blocks = await run(_SnsTopicsProcessor(manager), cmd())  # type: ignore[arg-type]
    assert blocks[1]["rows"] == [["orders", arn]]
    assert blocks[1]["rowCommands"] == [f"aws sns subscriptions {arn}"]
    _, blocks = await run(_SnsTopicsProcessor(manager), cmd(output="text"))  # type: ignore[arg-type]
    assert blocks == [{"type": "list", "items": [arn]}]
    _, blocks = await run(_SnsPublishProcessor(manager), cmd(arn, message="hi"))  # type: ignore[arg-type]
    assert blocks == [progress(f"Publishing to {arn} ..."),
                      {"type": "text", "value": "Message published successfully. MessageId: m-1", "style": "success"}]
    code, blocks = await run(_SnsPublishProcessor(manager), cmd(arn))  # type: ignore[arg-type]
    assert (code, blocks[0]["value"]) == (1, "Error: --message is required. Usage: sns publish <topic-arn> --message <message>")
    _, blocks = await run(_SnsSubscriptionsProcessor(manager), cmd())  # type: ignore[arg-type]
    assert blocks[-1] == {"type": "text", "value": "No SNS subscriptions found.", "style": "info"}


async def test_sqs_list_receive_send() -> None:
    url = "https://sqs.eu-north-1.amazonaws.com/123456789012/orders"
    client = FakeClient(
        list_queues={"QueueUrls": [url]},
        receive_message={"Messages": [{"MessageId": "m-1", "Body": "hello", "ReceiptHandle": "r"}]},
        send_message={"MessageId": "m-2"},
    )
    manager = FakeManager(client)
    _, blocks = await run(_SqsListProcessor(manager), cmd(region="eu-north-1"))  # type: ignore[arg-type]
    assert manager.requested == [("sqs", "eu-north-1")]
    assert blocks[1]["headers"] == ["Name", "URL"]
    assert blocks[1]["rows"] == [["orders", url]]
    _, blocks = await run(_SqsListProcessor(manager), cmd(output="list"))  # type: ignore[arg-type]
    assert blocks[1]["type"] == "table"  # the old default "list" is now the table
    _, blocks = await run(_SqsListProcessor(manager), cmd(output="text"))  # type: ignore[arg-type]
    assert blocks == [{"type": "list", "items": [url]}]
    _, blocks = await run(_SqsListProcessor(FakeManager(FakeClient(list_queues={}))), cmd())  # type: ignore[arg-type]
    assert blocks[-1] == {"type": "text", "value": "No SQS queues found.", "style": "info"}

    _, blocks = await run(_SqsReceiveProcessor(manager), cmd(url))  # type: ignore[arg-type]
    assert blocks[0] == progress("Receiving messages ...")
    assert blocks[1]["headers"] == ["Message ID", "Body"]
    assert blocks[1]["rows"] == [["m-1", "hello"]]
    _, blocks = await run(_SqsReceiveProcessor(manager), cmd(url, output="json"))  # type: ignore[arg-type]
    assert blocks == [{"type": "json", "value": [{"MessageId": "m-1", "Body": "hello", "ReceiptHandle": "r"}]}]
    _, blocks = await run(_SqsSendProcessor(manager), cmd(url, message="hi"))  # type: ignore[arg-type]
    assert blocks == [progress("Sending the message ..."),
                      {"type": "text", "value": "Message sent successfully. MessageId: m-2", "style": "success"}]


# ---------------------------------------------------------------------------
# ecs, dynamodb, iam
# ---------------------------------------------------------------------------


async def test_ecs_commands() -> None:
    client = FakeClient(
        list_clusters={"clusterArns": ["arn:c/main"]},
        describe_clusters={"clusters": [{"clusterName": "main", "status": "ACTIVE", "runningTasksCount": 2}]},
        list_services={"serviceArns": ["arn:s/web"]},
        describe_services={"services": [{"serviceName": "web", "status": "ACTIVE", "desiredCount": 2, "runningCount": 2}]},
        list_tasks={"taskArns": ["arn:t/abc"]},
        describe_tasks={"tasks": [{"taskArn": "arn:aws:ecs:task/main/abc", "lastStatus": "RUNNING",
                                   "taskDefinitionArn": "arn:td/web:3", "startedAt": T0}]},
    )
    manager = FakeManager(client)
    _, blocks = await run(_EcsClustersProcessor(manager), cmd())  # type: ignore[arg-type]
    assert blocks[0] == progress("Listing ECS clusters ...")
    assert blocks[1]["rows"] == [["main", "ACTIVE", 2, 0]]
    assert blocks[1]["rowCommands"] == ["aws ecs services main"]
    _, blocks = await run(_EcsServicesProcessor(manager), cmd("main"))  # type: ignore[arg-type]
    assert blocks[1]["rows"] == [["web", "ACTIVE", 2, 2, 0]]
    assert blocks[2] == {"type": "actions", "items": [{"label": "Tasks", "command": "aws ecs tasks main"}]}
    _, blocks = await run(_EcsServicesProcessor(manager), cmd("main", output="json"))  # type: ignore[arg-type]
    assert [b["type"] for b in blocks] == ["json"]
    _, blocks = await run(_EcsTasksProcessor(manager), cmd("main"))  # type: ignore[arg-type]
    assert blocks[1]["rows"] == [["abc", "RUNNING", "web:3", T0_ISO]]
    _, blocks = await run(_EcsTasksProcessor(manager), cmd("main", output="text"))  # type: ignore[arg-type]
    assert blocks == [{"type": "text", "value": "abc\tRUNNING\tweb:3\t2026-11-25 10:04:05"}]
    empty = FakeManager(FakeClient(list_clusters={"clusterArns": []}))
    _, blocks = await run(_EcsClustersProcessor(empty), cmd())  # type: ignore[arg-type]
    assert blocks == [progress("Listing ECS clusters ..."), {"type": "text", "value": "No ECS clusters found.", "style": "info"}]
    assert [c[0] for c in empty.client.calls] == ["list_clusters"]


async def test_dynamodb_commands() -> None:
    client = FakeClient(
        list_tables={"TableNames": ["orders"]},
        describe_table={"Table": {"TableName": "orders", "TableStatus": "ACTIVE", "ItemCount": 3, "TableSizeBytes": 2048,
                                  "KeySchema": [{"AttributeName": "id", "KeyType": "HASH"}], "CreationDateTime": T0}},
        scan={"Items": [{"id": {"S": "1"}}]},
        query={"Items": []},
    )
    manager = FakeManager(client)
    _, blocks = await run(_DynamoDbTablesProcessor(manager), cmd())  # type: ignore[arg-type]
    assert blocks[1]["rows"] == [["orders"]]
    assert blocks[1]["rowCommands"] == ["aws dynamodb describe orders"]
    _, blocks = await run(_DynamoDbTablesProcessor(manager), cmd(output="json"))  # type: ignore[arg-type]
    assert blocks == [{"type": "json", "value": ["orders"]}]
    _, blocks = await run(_DynamoDbDescribeProcessor(manager), cmd("orders"))  # type: ignore[arg-type]
    assert blocks[1] == {"type": "heading", "text": "orders", "icon": "db"}
    entries = {e["key"]: e for e in blocks[2]["entries"]}
    assert entries["TableSizeBytes"] == {"key": "TableSizeBytes", "value": 2048, "type": "bytes"}
    assert entries["KeySchema"]["value"] == "id (HASH)"
    assert blocks[3]["items"] == [{"label": "Scan", "command": "aws dynamodb scan orders"}]
    _, blocks = await run(_DynamoDbDescribeProcessor(manager), cmd("orders"), version=1)  # type: ignore[arg-type]
    assert {"key": "TableSizeBytes", "value": "2.0 KB"} in blocks[2]["entries"]
    _, blocks = await run(_DynamoDbScanProcessor(manager), cmd("orders"))  # type: ignore[arg-type]
    assert blocks == [progress("Scanning orders ..."), {"type": "json", "value": [{"id": {"S": "1"}}]}]
    code, blocks = await run(_DynamoDbQueryProcessor(manager), cmd("orders"))  # type: ignore[arg-type]
    assert code == 1 and blocks[0]["value"].startswith("Error: --key (KeyConditionExpression) is required.")
    _, blocks = await run(_DynamoDbQueryProcessor(manager), cmd("orders", key="id = :id"))  # type: ignore[arg-type]
    assert blocks == [progress("Querying orders ..."), {"type": "json", "value": []}]


async def test_iam_commands() -> None:
    client = FakeClient(
        list_users={"Users": [{"UserName": "ana", "UserId": "U1", "Arn": "arn:u", "CreateDate": T0}]},
        list_roles={"Roles": []},
        list_policies={"Policies": [{"PolicyName": "p", "Arn": "arn:p", "AttachmentCount": 2}]},
    )
    manager = FakeManager(client)
    _, blocks = await run(_IamUsersProcessor(manager), cmd())  # type: ignore[arg-type]
    assert blocks[1]["headers"] == ["User Name", "User ID", "ARN", "Created"]
    assert blocks[1]["rows"] == [["ana", "U1", "arn:u", T0_ISO]]
    _, blocks = await run(_IamUsersProcessor(manager), cmd(output="text"))  # type: ignore[arg-type]
    assert blocks == [{"type": "text", "value": "ana\tU1\tarn:u\t2026-11-25"}]
    _, blocks = await run(_IamRolesProcessor(manager), cmd())  # type: ignore[arg-type]
    assert blocks[-1] == {"type": "text", "value": "No IAM roles found.", "style": "info"}
    _, blocks = await run(_IamPoliciesProcessor(manager), cmd())  # type: ignore[arg-type]
    assert blocks[1]["headers"] == ["Policy Name", "ARN", "Attachments"]
    assert blocks[1]["rows"] == [["p", "arn:p", 2]]
    assert client.calls[-1] == ("list_policies", {"Scope": "Local"})
    code, blocks = await run(_IamUsersProcessor(FakeManager(FakeClient(list_users=RuntimeError("x")))), cmd())  # type: ignore[arg-type]
    assert (code, blocks[-1]["value"]) == (1, "Error: Failed to list IAM users: x")


async def test_the_text_method_is_derived_from_the_output_method() -> None:
    manager = FakeManager(FakeClient(list_queues={"QueueUrls": []}))
    text = await _SqsListProcessor(manager).handle_async(cmd())  # type: ignore[arg-type]
    assert "No SQS queues found." in text


async def test_s3_cp_encodes_special_characters_of_the_source_key_on_the_wire() -> None:
    import boto3

    seen: list[str] = []
    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y")

    def before_send(request: Any, **_: Any) -> Any:
        from botocore.awsrequest import AWSResponse

        value = request.headers["x-amz-copy-source"]
        seen.append(value.decode() if isinstance(value, bytes) else value)
        return AWSResponse(request.url, 200, {}, type("B", (), {"content": b"<CopyObjectResult/>", "read": lambda self, *a: b"<CopyObjectResult/>"})())

    client.meta.events.register("before-send.s3.CopyObject", before_send)
    manager = FakeManager(client)
    for key, expected in [("a b", "a%20b"), ("p%q", "p%25q"), ("a+b", "a%2Bb"), ("a#b", "a%23b"), ("a?b", "a%3Fb")]:
        await run(_S3CpProcessor(manager), cmd(f"s3://src/{key}", dest="s3://dst/y"))  # type: ignore[arg-type]
        assert seen[-1] == f"src/{expected}", key

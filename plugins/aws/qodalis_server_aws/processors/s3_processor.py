from __future__ import annotations

import re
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
    confirm_destructive,
    format_bytes,
    is_dry_run,
    iso_date,
    region_of,
    with_progress,
    write_error,
    write_list,
    write_sub_commands,
    yes_parameter,
)


def _parse_s3_uri(uri: str) -> tuple[str, str] | None:
    """Parses an S3 URI into a (bucket, key) tuple, or ``None`` when it is not one."""
    match = re.match(r"^s3://([^/]+)/?(.*)$", uri)
    if not match:
        return None
    return match.group(1), match.group(2)


class _S3LsProcessor(CliCommandProcessor):
    """Lists S3 buckets or objects within a bucket prefix."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "ls"

    @property
    def description(self) -> str:
        return "List S3 buckets or objects in a bucket"

    @property
    def value_required(self) -> bool | None:
        return False

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Buckets (no value) or the objects at an S3 URI: a typed table (``--output json|text`` as before)."""
        client = self._credential_manager.get_client("s3", region=region_of(command))
        value = get_positional_text(command)

        if not value:
            try:
                response = with_progress(out, command, "Listing buckets ...", client.list_buckets)
                buckets = response.get("Buckets", [])
                if not buckets:
                    out.info("No buckets found.")
                    return 0
                return write_list(
                    out, command,
                    raw=buckets,
                    text_items=[
                        f"{b['CreationDate'].strftime('%Y-%m-%d') if b.get('CreationDate') else '(unknown)'}  {b.get('Name', '(unknown)')}"
                        for b in buckets
                    ],
                    rows=[[b.get("Name"), iso_date(b.get("CreationDate"))] for b in buckets],
                    columns=[col.text("Name"), col.datetime("Created")],
                    row_command=[f"aws s3 ls s3://{b['Name']}" if b.get("Name") else None for b in buckets],
                )
            except Exception as exc:
                return write_error(out, f"Failed to list buckets: {exc}")

        parsed = _parse_s3_uri(value)
        if not parsed:
            return write_error(out, f'Invalid S3 URI: "{value}". Expected format: s3://bucket[/prefix]')
        bucket, prefix = parsed

        def list_objects() -> list[dict[str, Any]]:
            paginator = client.get_paginator("list_objects_v2")
            found: list[dict[str, Any]] = []
            for page in paginator.paginate(Bucket=bucket, Prefix=prefix or ""):
                found.extend(page.get("Contents", []))
            return found

        try:
            objects = with_progress(out, command, f"Listing objects in s3://{bucket}/{prefix} ...", list_objects)
            if not objects:
                out.info(f"No objects found in s3://{bucket}/{prefix}")
                return 0
            return write_list(
                out, command,
                raw=objects,
                text_rows=[
                    [
                        obj["LastModified"].strftime("%Y-%m-%d %H:%M:%S") if obj.get("LastModified") else "(unknown)",
                        format_bytes(obj.get("Size", 0)),
                        obj.get("Key", ""),
                    ]
                    for obj in objects
                ],
                rows=[[iso_date(obj.get("LastModified")), obj.get("Size"), obj.get("Key")] for obj in objects],
                columns=[col.datetime("Last Modified"), col.bytes("Size"), col.text("Key")],
                row_command=[f"aws s3 presign s3://{bucket}/{obj['Key']}" if obj.get("Key") else None for obj in objects],
            )
        except Exception as exc:
            return write_error(out, f"Failed to list objects: {exc}")


class _S3CpProcessor(CliCommandProcessor):
    """Copies objects between S3 locations (S3-to-S3 only)."""
    destructive = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    required_permissions = [AWS_WRITE]

    @property
    def command(self) -> str:
        return "cp"

    @property
    def description(self) -> str:
        return "Copy objects between S3 locations (S3-to-S3 only)"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="dest", description="Destination S3 URI (s3://bucket/key)", required=True, type="string", aliases=["-d"]),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Copies an S3 object from the source URI to the destination URI."""
        source = get_positional_text(command)
        dest = command.args.get("dest")

        if not source:
            return write_error(out, "Source S3 URI is required. Usage: s3 cp <s3://bucket/key> --dest <s3://bucket/key>")
        if not dest:
            return write_error(out, "Destination is required. Use --dest <s3://bucket/key>.")
        src_parsed = _parse_s3_uri(source)
        if not src_parsed or not src_parsed[1]:
            return write_error(out, f'Invalid source S3 URI: "{source}". Expected format: s3://bucket/key')
        dst_parsed = _parse_s3_uri(str(dest))
        if not dst_parsed or not dst_parsed[1]:
            return write_error(out, f'Invalid destination S3 URI: "{dest}". Expected format: s3://bucket/key')

        client = self._credential_manager.get_client("s3", region=region_of(command))
        try:
            with_progress(out, command, f"Copying {source} to {dest} ...", lambda: client.copy_object(
                Bucket=dst_parsed[0], Key=dst_parsed[1], CopySource={"Bucket": src_parsed[0], "Key": src_parsed[1]},
            ))
        except Exception as exc:
            return write_error(out, f"Failed to copy object: {exc}")
        out.success(f"Copied {source} to {dest}")
        return 0


class _S3RmProcessor(CliCommandProcessor):
    """Deletes an S3 object."""
    destructive = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    required_permissions = [AWS_WRITE]

    @property
    def command(self) -> str:
        return "rm"

    @property
    def description(self) -> str:
        return "Delete an S3 object"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="dry-run", description="Preview without deleting", required=False, type="boolean"),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            yes_parameter("Delete the object without asking"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Deletes the S3 object after a confirm (``--yes`` skips it); ``--dry-run`` previews it."""
        value = get_positional_text(command)
        if not value:
            return write_error(out, "S3 URI is required. Usage: s3 rm <s3://bucket/key>")
        parsed = _parse_s3_uri(value)
        if not parsed or not parsed[1]:
            return write_error(out, f'Invalid S3 URI: "{value}". Expected format: s3://bucket/key')
        if is_dry_run(command):
            out.warning(f"[DRY RUN] Would delete {value}")
            return 0
        if not await confirm_destructive(command, out, f"Delete {value}?"):
            out.info("Not deleted.")
            return 0

        client = self._credential_manager.get_client("s3", region=region_of(command))
        try:
            with_progress(out, command, f"Deleting {value} ...", lambda: client.delete_object(Bucket=parsed[0], Key=parsed[1]))
        except Exception as exc:
            return write_error(out, f"Failed to delete object: {exc}")
        out.success(f"Deleted {value}")
        return 0


class _S3MbProcessor(CliCommandProcessor):
    """Creates a new S3 bucket."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    required_permissions = [AWS_WRITE]

    @property
    def command(self) -> str:
        return "mb"

    @property
    def description(self) -> str:
        return "Create an S3 bucket"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Creates the bucket; action List."""
        bucket_name = get_positional_text(command)
        if not bucket_name:
            return write_error(out, "Bucket name is required. Usage: s3 mb <bucket-name>")

        client = self._credential_manager.get_client("s3", region=region_of(command))
        try:
            with_progress(out, command, f"Creating bucket {bucket_name} ...", lambda: client.create_bucket(Bucket=bucket_name))
        except Exception as exc:
            return write_error(out, f"Failed to create bucket: {exc}")
        out.success(f'Bucket "{bucket_name}" created successfully.')
        out.actions([{"label": "List", "command": f"aws s3 ls s3://{bucket_name}"}])
        return 0


class _S3RbProcessor(CliCommandProcessor):
    """Deletes an S3 bucket."""
    destructive = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    required_permissions = [AWS_WRITE]

    @property
    def command(self) -> str:
        return "rb"

    @property
    def description(self) -> str:
        return "Delete an S3 bucket"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="dry-run", description="Preview without deleting", required=False, type="boolean"),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            yes_parameter("Delete the bucket without asking"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Deletes the bucket after a confirm (``--yes`` skips it); ``--dry-run`` previews it."""
        bucket_name = get_positional_text(command)
        if not bucket_name:
            return write_error(out, "Bucket name is required. Usage: s3 rb <bucket-name>")
        if is_dry_run(command):
            out.warning(f'[DRY RUN] Would delete bucket "{bucket_name}"')
            return 0
        if not await confirm_destructive(command, out, f"Delete bucket {bucket_name}?"):
            out.info("Not deleted.")
            return 0

        client = self._credential_manager.get_client("s3", region=region_of(command))
        try:
            with_progress(out, command, f"Deleting bucket {bucket_name} ...", lambda: client.delete_bucket(Bucket=bucket_name))
        except Exception as exc:
            return write_error(out, f"Failed to delete bucket: {exc}")
        out.success(f'Bucket "{bucket_name}" deleted successfully.')
        return 0


class _S3PresignProcessor(CliCommandProcessor):
    """Generates a pre-signed URL for an S3 object."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "presign"

    @property
    def description(self) -> str:
        return "Generate a pre-signed URL for an S3 object"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="expires", description="URL expiration in seconds (default: 3600)", required=False, type="number", aliases=["-e"], default_value="3600"),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The pre-signed GET URL (signed locally, no progress) and its lifetime."""
        value = get_positional_text(command)
        if not value:
            return write_error(out, "S3 URI is required. Usage: s3 presign <s3://bucket/key>")
        parsed = _parse_s3_uri(value)
        if not parsed or not parsed[1]:
            return write_error(out, f'Invalid S3 URI: "{value}". Expected format: s3://bucket/key')
        try:
            expires_in = int(command.args.get("expires", 3600))
        except (ValueError, TypeError):
            return write_error(out, "--expires must be a positive number of seconds.")
        if expires_in <= 0:
            return write_error(out, "--expires must be a positive number of seconds.")

        client = self._credential_manager.get_client("s3", region=region_of(command))
        try:
            url = client.generate_presigned_url(
                "get_object", Params={"Bucket": parsed[0], "Key": parsed[1]}, ExpiresIn=expires_in,
            )
        except Exception as exc:
            return write_error(out, f"Failed to generate pre-signed URL: {exc}")
        out.text(url)
        out.info(f"Expires in {expires_in} seconds.")
        return 0


class AwsS3Processor(CliCommandProcessor):
    """Parent processor for S3 sub-commands (ls, cp, rm, mb, rb, presign)."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._sub_processors: list[ICliCommandProcessor] = [
            _S3LsProcessor(credential_manager),
            _S3CpProcessor(credential_manager),
            _S3RmProcessor(credential_manager),
            _S3MbProcessor(credential_manager),
            _S3RbProcessor(credential_manager),
            _S3PresignProcessor(credential_manager),
        ]

    @property
    def command(self) -> str:
        return "s3"

    @property
    def description(self) -> str:
        return "Amazon S3 operations — list, copy, remove objects and buckets"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        """Returns sub-processors for S3 operations."""
        return self._sub_processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return write_sub_commands(out, "aws s3", self.description, self._sub_processors)

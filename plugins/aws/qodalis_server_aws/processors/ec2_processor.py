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
    EC2_STATE_TONES,
    confirm_destructive,
    is_dry_run,
    iso_date,
    region_of,
    with_progress,
    write_error,
    write_list,
    write_sub_commands,
    yes_parameter,
)


def _name_tag(inst: dict[str, Any]) -> str | None:
    return next((t.get("Value") for t in inst.get("Tags", []) or [] if t.get("Key") == "Name"), None)


class _Ec2ListProcessor(CliCommandProcessor):
    """Lists all EC2 instances with key details."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "list"

    @property
    def description(self) -> str:
        return "List all EC2 instances"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The instances: a typed table (State a status), rows open ``aws ec2 describe <id>``."""
        client = self._credential_manager.get_client("ec2", region=region_of(command))
        try:
            response = with_progress(out, command, "Listing instances ...", client.describe_instances)
        except Exception as exc:
            return write_error(out, f"Failed to list instances: {exc}")
        instances: list[dict[str, Any]] = []
        for reservation in response.get("Reservations", []):
            instances.extend(reservation.get("Instances", []))
        if not instances:
            out.info("No instances found.")
            return 0
        return write_list(
            out, command,
            raw=instances,
            text_rows=[
                [
                    inst.get("InstanceId", "(unknown)"),
                    _name_tag(inst) or "(none)",
                    inst.get("State", {}).get("Name", "(unknown)"),
                    inst.get("InstanceType", "(unknown)"),
                    inst.get("PublicIpAddress", "(none)"),
                ]
                for inst in instances
            ],
            rows=[
                [inst.get("InstanceId"), _name_tag(inst), (inst.get("State") or {}).get("Name"), inst.get("InstanceType"),
                 inst.get("PublicIpAddress")]
                for inst in instances
            ],
            columns=[col.code("Instance ID"), col.text("Name"), col.status("State", EC2_STATE_TONES), col.text("Type"),
                     col.text("Public IP")],
            row_command=[f"aws ec2 describe {inst['InstanceId']}" if inst.get("InstanceId") else None for inst in instances],
        )


class _Ec2DescribeProcessor(CliCommandProcessor):
    """Describes a single EC2 instance in detail."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "describe"

    @property
    def description(self) -> str:
        return "Describe an EC2 instance"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """A heading, a typed key-value of the instance and the actions its state allows."""
        instance_id = get_positional_text(command)
        if not instance_id:
            return write_error(out, "Instance ID is required. Usage: ec2 describe <instance-id>")
        client = self._credential_manager.get_client("ec2", region=region_of(command))
        try:
            response = with_progress(out, command, f"Describing instance {instance_id} ...",
                                     lambda: client.describe_instances(InstanceIds=[instance_id]))
        except Exception as exc:
            return write_error(out, f"Failed to describe instance: {exc}")
        instances: list[dict[str, Any]] = []
        for reservation in response.get("Reservations", []):
            instances.extend(reservation.get("Instances", []))
        if not instances:
            return write_error(out, f'Instance "{instance_id}" not found.')

        inst = instances[0]
        name = _name_tag(inst)
        state = (inst.get("State") or {}).get("Name")
        groups = ", ".join(f"{sg.get('GroupId', '')} ({sg.get('GroupName', '')})" for sg in inst.get("SecurityGroups", []) or [])
        out.heading(name or inst.get("InstanceId") or instance_id, icon="server")
        out.key_value([
            {"key": "Instance ID", "value": inst.get("InstanceId", "(unknown)")},
            {"key": "Name", "value": name or "(none)"},
            {"key": "State", "value": state, "type": "status", "tones": EC2_STATE_TONES},
            {"key": "Type", "value": inst.get("InstanceType", "(unknown)")},
            {"key": "Availability Zone", "value": (inst.get("Placement") or {}).get("AvailabilityZone", "(unknown)")},
            {"key": "Public IP", "value": inst.get("PublicIpAddress", "(none)")},
            {"key": "Private IP", "value": inst.get("PrivateIpAddress", "(none)")},
            {"key": "Launch Time", "value": iso_date(inst.get("LaunchTime")), "type": "datetime"},
            {"key": "Security Groups", "value": groups or "(none)"},
        ])
        if state == "stopped":
            out.actions([{"label": "Start", "command": f"aws ec2 start {instance_id}"}])
        elif state == "running":
            out.actions([
                {"label": "Stop", "command": f"aws ec2 stop {instance_id}", "tone": "error"},
                {"label": "Reboot", "command": f"aws ec2 reboot {instance_id}"},
            ])
        return 0


class _Ec2StartProcessor(CliCommandProcessor):
    """Starts a stopped EC2 instance."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    required_permissions = [AWS_WRITE]

    @property
    def command(self) -> str:
        return "start"

    @property
    def description(self) -> str:
        return "Start an EC2 instance"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Starts the instance (not destructive: no confirm)."""
        instance_id = get_positional_text(command)
        if not instance_id:
            return write_error(out, "Instance ID is required. Usage: ec2 start <instance-id>")
        client = self._credential_manager.get_client("ec2", region=region_of(command))
        try:
            with_progress(out, command, f"Starting instance {instance_id} ...",
                          lambda: client.start_instances(InstanceIds=[instance_id]))
        except Exception as exc:
            return write_error(out, f"Failed to start instance: {exc}")
        out.success(f"Starting instance {instance_id}... done")
        return 0


class _Ec2StopProcessor(CliCommandProcessor):
    """Stops a running EC2 instance."""
    destructive = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    required_permissions = [AWS_WRITE]

    @property
    def command(self) -> str:
        return "stop"

    @property
    def description(self) -> str:
        return "Stop an EC2 instance"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="dry-run", description="Preview without stopping", required=False, type="boolean"),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            yes_parameter("Stop the instance without asking"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Stops the instance after a confirm (``--yes`` skips it); ``--dry-run`` previews it."""
        instance_id = get_positional_text(command)
        if not instance_id:
            return write_error(out, "Instance ID is required. Usage: ec2 stop <instance-id>")
        if is_dry_run(command):
            out.warning(f"[DRY RUN] Would stop instance {instance_id}")
            return 0
        if not await confirm_destructive(command, out, f"Stop instance {instance_id}?"):
            out.info("Not stopped.")
            return 0
        client = self._credential_manager.get_client("ec2", region=region_of(command))
        try:
            with_progress(out, command, f"Stopping instance {instance_id} ...",
                          lambda: client.stop_instances(InstanceIds=[instance_id]))
        except Exception as exc:
            return write_error(out, f"Failed to stop instance: {exc}")
        out.success(f"Stopping instance {instance_id}... done")
        return 0


class _Ec2RebootProcessor(CliCommandProcessor):
    """Reboots an EC2 instance."""
    destructive = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    required_permissions = [AWS_WRITE]

    @property
    def command(self) -> str:
        return "reboot"

    @property
    def description(self) -> str:
        return "Reboot an EC2 instance"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="dry-run", description="Preview without rebooting", required=False, type="boolean"),
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Reboots the instance (not destructive: no confirm); ``--dry-run`` previews it."""
        instance_id = get_positional_text(command)
        if not instance_id:
            return write_error(out, "Instance ID is required. Usage: ec2 reboot <instance-id>")
        if is_dry_run(command):
            out.warning(f"[DRY RUN] Would reboot instance {instance_id}")
            return 0
        client = self._credential_manager.get_client("ec2", region=region_of(command))
        try:
            with_progress(out, command, f"Rebooting instance {instance_id} ...",
                          lambda: client.reboot_instances(InstanceIds=[instance_id]))
        except Exception as exc:
            return write_error(out, f"Failed to reboot instance: {exc}")
        out.success(f"Rebooting instance {instance_id}... done")
        return 0


class _Ec2SgListProcessor(CliCommandProcessor):
    """Lists all EC2 security groups."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "list"

    @property
    def description(self) -> str:
        return "List all security groups"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The security groups: a typed table."""
        client = self._credential_manager.get_client("ec2", region=region_of(command))
        try:
            response = with_progress(out, command, "Listing security groups ...", client.describe_security_groups)
        except Exception as exc:
            return write_error(out, f"Failed to list security groups: {exc}")
        groups = response.get("SecurityGroups", [])
        if not groups:
            out.info("No security groups found.")
            return 0
        return write_list(
            out, command,
            raw=groups,
            text_rows=[
                [sg.get("GroupId", "(unknown)"), sg.get("GroupName", "(unknown)"), sg.get("VpcId", "(none)"),
                 sg.get("Description", "(none)")]
                for sg in groups
            ],
            rows=[[sg.get("GroupId"), sg.get("GroupName"), sg.get("VpcId"), sg.get("Description")] for sg in groups],
            columns=[col.code("Group ID"), col.text("Group Name"), col.code("VPC ID"), col.text("Description")],
        )


class _Ec2SgProcessor(CliCommandProcessor):
    """Parent processor for EC2 security group sub-commands."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._sub_processors: list[ICliCommandProcessor] = [
            _Ec2SgListProcessor(credential_manager),
        ]

    @property
    def command(self) -> str:
        return "sg"

    @property
    def description(self) -> str:
        return "EC2 security group operations"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        """Returns sub-processors for security group operations."""
        return self._sub_processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return write_sub_commands(out, "aws ec2 sg", self.description, self._sub_processors)


class AwsEc2Processor(CliCommandProcessor):
    """Parent processor for EC2 sub-commands (list, describe, start, stop, reboot, sg)."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._sub_processors: list[ICliCommandProcessor] = [
            _Ec2ListProcessor(credential_manager),
            _Ec2DescribeProcessor(credential_manager),
            _Ec2StartProcessor(credential_manager),
            _Ec2StopProcessor(credential_manager),
            _Ec2RebootProcessor(credential_manager),
            _Ec2SgProcessor(credential_manager),
        ]

    @property
    def command(self) -> str:
        return "ec2"

    @property
    def description(self) -> str:
        return "Amazon EC2 operations — manage instances and security groups"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        """Returns sub-processors for EC2 operations."""
        return self._sub_processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return write_sub_commands(out, "aws ec2", self.description, self._sub_processors)

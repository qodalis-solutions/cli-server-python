from __future__ import annotations


from qodalis_server_abstractions import (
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
    iso_date,
    region_of,
    with_progress,
    write_error,
    write_list,
    write_sub_commands,
)


class _IamUsersProcessor(CliCommandProcessor):
    """Lists all IAM users."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "users"

    @property
    def description(self) -> str:
        return "List IAM users"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The users: a typed table (Created a datetime)."""
        client = self._credential_manager.get_client("iam", region=region_of(command))
        try:
            response = with_progress(out, command, "Listing IAM users ...", client.list_users)
        except Exception as exc:
            return write_error(out, f"Failed to list IAM users: {exc}")
        items = response.get("Users", [])
        if not items:
            out.info("No IAM users found.")
            return 0
        return write_list(
            out, command,
            raw=items,
            text_rows=[
                [
                    i.get("UserName", "(unknown)"),
                    i.get("UserId", "(unknown)"),
                    i.get("Arn", "(unknown)"),
                    i["CreateDate"].strftime("%Y-%m-%d") if i.get("CreateDate") else "(unknown)",
                ]
                for i in items
            ],
            rows=[[i.get("UserName"), i.get("UserId"), i.get("Arn"), iso_date(i.get("CreateDate"))] for i in items],
            columns=[col.text("User Name"), col.code("User ID"), col.code("ARN"), col.datetime("Created")],
        )


class _IamRolesProcessor(CliCommandProcessor):
    """Lists all IAM roles."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "roles"

    @property
    def description(self) -> str:
        return "List IAM roles"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The roles: a typed table (Created a datetime)."""
        client = self._credential_manager.get_client("iam", region=region_of(command))
        try:
            response = with_progress(out, command, "Listing IAM roles ...", client.list_roles)
        except Exception as exc:
            return write_error(out, f"Failed to list IAM roles: {exc}")
        items = response.get("Roles", [])
        if not items:
            out.info("No IAM roles found.")
            return 0
        return write_list(
            out, command,
            raw=items,
            text_rows=[
                [
                    i.get("RoleName", "(unknown)"),
                    i.get("RoleId", "(unknown)"),
                    i.get("Arn", "(unknown)"),
                    i["CreateDate"].strftime("%Y-%m-%d") if i.get("CreateDate") else "(unknown)",
                ]
                for i in items
            ],
            rows=[[i.get("RoleName"), i.get("RoleId"), i.get("Arn"), iso_date(i.get("CreateDate"))] for i in items],
            columns=[col.text("Role Name"), col.code("Role ID"), col.code("ARN"), col.datetime("Created")],
        )


class _IamPoliciesProcessor(CliCommandProcessor):
    """Lists customer-managed IAM policies."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "policies"

    @property
    def description(self) -> str:
        return "List IAM policies (local/customer-managed)"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The customer-managed policies: a typed table."""
        client = self._credential_manager.get_client("iam", region=region_of(command))
        try:
            response = with_progress(out, command, "Listing IAM policies ...", lambda: client.list_policies(Scope="Local"))
        except Exception as exc:
            return write_error(out, f"Failed to list IAM policies: {exc}")
        policies = response.get("Policies", [])
        if not policies:
            out.info("No IAM policies found.")
            return 0
        return write_list(
            out, command,
            raw=policies,
            text_rows=[
                [p.get("PolicyName", "(unknown)"), p.get("Arn", "(unknown)"), str(p.get("AttachmentCount", 0))]
                for p in policies
            ],
            rows=[[p.get("PolicyName"), p.get("Arn"), p.get("AttachmentCount", 0)] for p in policies],
            columns=[col.text("Policy Name"), col.code("ARN"), col.number("Attachments")],
        )


class AwsIamProcessor(CliCommandProcessor):
    """Parent processor for IAM sub-commands (users, roles, policies)."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._sub_processors: list[ICliCommandProcessor] = [
            _IamUsersProcessor(credential_manager),
            _IamRolesProcessor(credential_manager),
            _IamPoliciesProcessor(credential_manager),
        ]

    @property
    def command(self) -> str:
        return "iam"

    @property
    def description(self) -> str:
        return "AWS IAM operations — users, roles, policies"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        """Returns sub-processors for IAM operations."""
        return self._sub_processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return write_sub_commands(out, "aws iam", self.description, self._sub_processors)

"""The settings of the vault: ``secrets.keepVersions`` and ``secrets.dueSoonDays`` (spec 1b.2, 1b.3)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from qodalis_cli_server_abstractions.config import (
    CliConfigSectionDefinition,
    CliConfigSettingDefinition,
    CliConfigValidation,
    CliStoredConfigProvider,
)


@dataclass
class SecretSettings:
    """The live values the vault reads; the provider's ``apply`` updates them."""

    keep_versions: float = 10
    due_soon_days: float = 14
    #: The environments a secret can have a value for (spec 1b.6), comma separated.
    environments: str = "dev, staging, prod"


DEFAULT_SECRET_SETTINGS = SecretSettings()


def create_secrets_config_provider(live: SecretSettings) -> Any:
    """``secrets``: how many replaced versions a secret keeps and how early a secret counts as due soon."""

    def apply_keep(value: Any) -> None:
        live.keep_versions = value if isinstance(value, (int, float)) and not isinstance(value, bool) else DEFAULT_SECRET_SETTINGS.keep_versions

    def apply_soon(value: Any) -> None:
        live.due_soon_days = value if isinstance(value, (int, float)) and not isinstance(value, bool) else DEFAULT_SECRET_SETTINGS.due_soon_days

    def apply_environments(value: Any) -> None:
        live.environments = value if isinstance(value, str) else DEFAULT_SECRET_SETTINGS.environments

    return CliStoredConfigProvider(
        id="secrets",
        title="Secrets",
        description="The secrets vault: version history and the expiry warning",
        order=35,
        sections=[CliConfigSectionDefinition(id="secrets", title="Secrets vault", settings=[
            CliConfigSettingDefinition(
                key="keepVersions",
                label="Versions kept",
                description="How many replaced versions of a secret are kept, so it can be restored (0 keeps none; a lower number drops the oldest at the next change)",
                type="number",
                default=DEFAULT_SECRET_SETTINGS.keep_versions,
                validation=CliConfigValidation(min=0, max=50),
                unit="versions",
                placeholder="10",
                group="History",
                apply=apply_keep,
            ),
            CliConfigSettingDefinition(
                key="dueSoonDays",
                label="Warn before expiry",
                description='A secret counts as "due soon" this many days before it expires or before its rotation is due',
                type="number",
                default=DEFAULT_SECRET_SETTINGS.due_soon_days,
                validation=CliConfigValidation(min=0, max=365),
                unit="days",
                placeholder="14",
                group="Expiry",
                apply=apply_soon,
            ),
            CliConfigSettingDefinition(
                key="environments",
                label="Environments",
                description="The environments a secret can have its own value for (comma separated, lower case). The server runs in one of them (QCLI_ENVIRONMENT) and reads its value, else the base value",
                type="string",
                default=DEFAULT_SECRET_SETTINGS.environments,
                placeholder="dev, staging, prod",
                group="Environments",
                apply=apply_environments,
            ),
        ])],
    )

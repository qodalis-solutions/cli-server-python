"""The live settings of the identity plugin (config provider ``identity``, section ``settings``)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition, CliConfigSectionDefinition, CliStoredConfigProvider

#: The id of the settings provider.
IDENTITY_SETTINGS_ID = "identity"


@dataclass
class IdentitySettings:
    #: Whether a person who signs in with a provider and has no account gets one.
    sign_up: bool = False
    #: The groups of an account created by a sign-up; each must exist.
    sign_up_groups: list[str] = field(default_factory=lambda: ["users"])
    #: Link a sign-in to the one user whose email equals the provider's verified email (off: that hands an account to whoever
    #: controls the email there).
    link_by_email: bool = False
    #: Sign-up only for these email domains; empty: any.
    allowed_email_domains: list[str] = field(default_factory=list)
    #: Whether the users plugin's password form works (members of ``admin`` can always use it).
    password_sign_in: bool = True


def identity_setting_definitions(defaults: Optional[dict[str, Any]] = None) -> list[CliConfigSettingDefinition]:
    """The settings, with ``defaults`` (the code's options, by setting key) as the defaults."""
    base = IdentitySettings()
    d = {"signUp": base.sign_up, "signUpGroups": base.sign_up_groups, "linkByEmail": base.link_by_email,
         "allowedEmailDomains": base.allowed_email_domains, "passwordSignIn": base.password_sign_in, **(defaults or {})}
    return [
        CliConfigSettingDefinition(key="signUp", label="Sign-up", description="A person who signs in with a provider and has no account gets one", type="boolean", default=d["signUp"]),
        CliConfigSettingDefinition(key="signUpGroups", label="Sign-up groups", description="The groups of an account created by a sign-up (each must exist)", type="string[]", default=d["signUpGroups"], choices={"provider": "groups"}),
        CliConfigSettingDefinition(key="linkByEmail", label="Link by email", description="Sign in as the one user whose email equals the provider's verified email. Off by default: whoever controls that email at the provider gets the account", type="boolean", default=d["linkByEmail"]),
        CliConfigSettingDefinition(key="allowedEmailDomains", label="Allowed email domains", description="Sign-up only for these email domains (example.com); empty: any", type="string[]", default=d["allowedEmailDomains"], placeholder="example.com"),
        CliConfigSettingDefinition(key="passwordSignIn", label="Password sign-in", description="The password form works. Off: only members of admin can use it, so a broken provider never locks the operator out", type="boolean", default=d["passwordSignIn"]),
    ]


def create_identity_settings_provider(defaults: Optional[dict[str, Any]] = None) -> CliStoredConfigProvider:
    """A provider of the settings, for a plugin that was not given one (the entry gives the server's)."""
    return CliStoredConfigProvider(
        id=IDENTITY_SETTINGS_ID, title="Identity", description="Sign-in with external providers: sign-up, linking and the password form", order=72,
        sections=[CliConfigSectionDefinition(id="settings", title="Sign-in providers", settings=identity_setting_definitions(defaults))],
    )


def _list(value: Any) -> list[str]:
    items = value if isinstance(value, (list, tuple)) else [value] if isinstance(value, str) and value else []
    return [s for s in (str(v).strip() for v in items) if s]


def read_identity_settings(provider: Any) -> IdentitySettings:
    """The effective settings of a provider: the stored value, else the default."""

    def flag(key: str, fallback: bool) -> bool:
        v = provider.value("settings", key)
        return v if isinstance(v, bool) else fallback

    base = IdentitySettings()
    return IdentitySettings(
        sign_up=flag("signUp", base.sign_up),
        sign_up_groups=_list(provider.value("settings", "signUpGroups")),
        link_by_email=flag("linkByEmail", base.link_by_email),
        allowed_email_domains=[(d[1:] if d.startswith("@") else d).lower() for d in _list(provider.value("settings", "allowedEmailDomains"))],
        password_sign_in=flag("passwordSignIn", base.password_sign_in),
    )

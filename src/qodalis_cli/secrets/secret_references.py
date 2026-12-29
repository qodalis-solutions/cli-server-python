"""References to shared secrets: who may point at one, and when stored credentials may be reused (spec 1b.8, review findings 1, 2 and 9)."""

from __future__ import annotations

from typing import Any, Callable, Mapping, Optional, Sequence

from qodalis_cli_server_abstractions import CLI_SECRET_REFERENCE_REFUSAL

from .secret_access import SecretPerson

#: What every refusal of a reference says to someone who is not an administrator: the secret is missing, hidden, not for them or not shareable.  Nobody learns which.
SECRET_REFERENCE_REFUSAL = CLI_SECRET_REFERENCE_REFUSAL
#: What a field says when the address it is sent to changed and the stored credentials are not reused.
ENDPOINT_CHANGED = "enter it again: the address changed"


def names_environment(name: str) -> bool:
    """True when the name addresses an environment record (``name@env``), which a reference never resolves."""
    return "@" in name


def reference_problem(vault: Any, name: str, caller: Optional[SecretPerson], precise: Callable[[str], Optional[str]]) -> Optional[str]:
    """Why a reference to a shared secret is refused, or ``None``.  ``precise`` is the reason of the owner of the reference (a connection's or a mount's own
    checks: missing, managed, a plugin's, unreadable).  A caller (a person) must also be allowed to ``use`` the secret by the rules of the vault; whoever is
    not an administrator hears :data:`SECRET_REFERENCE_REFUSAL` for every refusal, so a reference cannot tell a hidden secret from a missing one.  Without a
    caller (code of the server) the precise reason is returned."""
    reason = f"there is no secret {name}" if names_environment(name) else precise(name)
    if caller is None or caller.admin:
        return reason
    if reason is not None:
        return SECRET_REFERENCE_REFUSAL
    return None if vault.permit(name, caller, "use").allowed else SECRET_REFERENCE_REFUSAL


def _effective(f: Any, settings: Mapping[str, Any]) -> str:
    v = settings.get(f.key)
    x = f.default if v is None or v == "" else v
    if x is None:
        return ""
    if isinstance(x, bool):
        return "true" if x else "false"
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    return str(x)


def secrets_to_enter_again(fields: Sequence[Any], before_settings: Mapping[str, Any], before_secrets: Mapping[str, Any], after: Mapping[str, Any], patch: Mapping[str, Any]) -> list[str]:
    """The secret fields whose stored value must not be reused because a field that names where credentials go differs from the saved record: the secret
    fields of the saved record that the patch leaves alone (a field the patch sets, references or clears is already the request's own)."""
    moved = any(getattr(f, "endpoint", False) is True and f.type != "secret" and _effective(f, before_settings) != _effective(f, after) for f in fields)
    if not moved:
        return []
    return [f.key for f in fields if f.type == "secret" and before_secrets.get(f.key) is not None and f.key not in patch]

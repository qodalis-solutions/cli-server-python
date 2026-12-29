"""Where a flow's ``secrets.<NAME>`` come from (the host, the environment, the plugin service ``flows.secrets``) and masking of
the values a run read."""

from __future__ import annotations

import os
from typing import Any, Callable, Mapping, Optional, Union

__all__ = ["call_with_flow", "FlowSecretReader", "FlowSecretResolver", "MIN_MASKED_SECRET_LENGTH", "SecretMasker", "create_secret_resolver"]

#: The flow that reads a secret (``{"id", "name"}``): the vault counts the use as ``flow:<id>`` and applies the rules of that flow.
FlowSecretReader = dict
FlowSecretResolver = Callable[..., Optional[str]]
#: Secret values of at least this many characters are masked.
MIN_MASKED_SECRET_LENGTH = 4


def _text(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def call_with_flow(fn: Callable[..., Any], name: str, flow: FlowSecretReader) -> Any:
    """A service written for the old signature (``get(name)``) does not get the flow."""
    import inspect

    try:
        params = inspect.signature(fn).parameters.values()
        takes = any(p.kind in (p.VAR_POSITIONAL, p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) for p in list(params)[1:])
    except (TypeError, ValueError):
        takes = True
    return fn(name, flow) if takes else fn(name)


def create_secret_resolver(host: Union[Mapping[str, str], Callable[[str], Optional[str]], None] = None,
                           env: Optional[Mapping[str, Optional[str]]] = None, service: Any = None) -> FlowSecretResolver:
    """The first of ``host`` (a map or a function ``name => value``), the environment (``QCLI_FLOW_SECRET_<NAME>``) and
    ``service`` (an object with ``get(name)``, or a function) that has the name; a missing secret is ``None``."""

    def resolve(name: str, flow: Optional[FlowSecretReader] = None) -> Optional[str]:
        if callable(host):
            found = _text(host(name))
        elif host is not None and name in host:
            found = _text(host[name])
        else:
            found = None
        if found is not None:
            return found
        from_env = _text((os.environ if env is None else env).get(f"QCLI_FLOW_SECRET_{name.upper()}"))
        if from_env is not None:
            return from_env
        if callable(service):
            return _text(service(name) if flow is None else call_with_flow(service, name, flow))
        if service is None:
            return None
        return _text(service.get(name) if flow is None else call_with_flow(service.get, name, flow))

    return resolve


class _SecretView(dict):
    """The ``secrets`` of an expression context: reading a name resolves it and remembers its value for masking.  It lists no
    names (an empty object), so a secret is never serialized by accident."""

    def __init__(self, masker: "SecretMasker", resolve: Optional[FlowSecretResolver], flow: Optional[FlowSecretReader] = None) -> None:
        super().__init__()
        self._masker = masker
        self._resolve = resolve
        self._flow = flow

    def get(self, key: Any, default: Any = None) -> Any:
        if not isinstance(key, str) or self._resolve is None:
            return default
        value = self._resolve(key, self._flow) if self._flow else self._resolve(key)
        if value is None:
            return default
        self._masker.add(value)
        return value


class SecretMasker:
    """Replaces every secret value read during a run with ``***`` (rows, run errors, logs, state)."""

    def __init__(self) -> None:
        self._values: set[str] = set()

    def add(self, value: str) -> None:
        if len(value) >= MIN_MASKED_SECRET_LENGTH:
            self._values.add(value)

    @property
    def size(self) -> int:
        return len(self._values)

    def text(self, text: str) -> str:
        if not self._values:
            return text
        out = text
        # Longest first, so a secret that contains another is replaced whole
        for secret in sorted(self._values, key=len, reverse=True):
            if secret in out:
                out = out.replace(secret, "***")
        return out

    def value(self, value: Any) -> Any:
        if not self._values or value is None:
            return value
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, dict):
            return {key: self.value(item) for key, item in value.items()}
        return value

    def reader(self, resolve: Optional[FlowSecretResolver], flow: Optional[FlowSecretReader] = None) -> dict[str, Any]:
        """A view of ``secrets`` for expressions (``flow``: the flow that reads, so the vault counts and checks it as that flow)."""
        return _SecretView(self, resolve, flow)

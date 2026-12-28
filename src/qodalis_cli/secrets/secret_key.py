"""The master keys of the secrets vault: where they come from (environment, key file, the host's code, a generated file) and how they are read."""

from __future__ import annotations

import base64
import binascii
import os
import re
from dataclasses import dataclass, field
from typing import Mapping, Optional, Sequence, Union

from .secret_crypto import secret_kid

CliSecretKeySource = str  # ``env``, ``file``, ``code``, ``generated`` or ``none``

_HEX = re.compile(r"^[0-9a-fA-F]{64}\Z")
_BASE64 = re.compile(r"^[A-Za-z0-9+/_-]+={0,2}\Z")


def parse_secret_key(text: str) -> bytes:
    """A master key as base64, base64url or hex of exactly 32 bytes; anything else raises ``ValueError``."""
    trimmed = text.strip()
    key: Optional[bytes] = None
    if _HEX.match(trimmed):
        key = bytes.fromhex(trimmed)
    elif _BASE64.match(trimmed):
        body = trimmed.rstrip("=").replace("-", "+").replace("_", "/")
        try:
            key = base64.b64decode(body + "=" * (-len(body) % 4))
        except (binascii.Error, ValueError):
            key = None
    if key is None or len(key) != 32:
        raise ValueError("a secrets key must be base64, base64url or hex of exactly 32 bytes")
    return key


def _key_of(value: Union[str, bytes]) -> bytes:
    if isinstance(value, str):
        return parse_secret_key(value)
    if len(value) != 32:
        raise ValueError("a secrets key must be exactly 32 bytes")
    return bytes(value)


@dataclass
class CliSecretKeys:
    """The master keys of a vault."""

    #: The key new secrets are wrapped under (``None``: none yet).
    current: Optional[bytes] = None
    source: CliSecretKeySource = "none"
    #: By kid: the current key and the previous ones.
    keys: dict[str, bytes] = field(default_factory=dict)


@dataclass
class CliSecretCodeKeys:
    """The host's code option ``secrets=...``: its key and the older keys that still open records."""

    key: Union[str, bytes, None] = None
    previous_keys: Sequence[Union[str, bytes]] = ()


def _write_new(file: str, text: str) -> None:
    fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(file, 0o600)


def generate_secret_key(data_dir: str) -> CliSecretKeys:
    """Creates ``<data_dir>/secrets.key`` with a new key (exclusive create, mode 0600), or reads it when another process created it first.
    Called on the first write of a vault that has no key."""
    file = os.path.join(data_dir, "secrets.key")
    os.makedirs(data_dir, exist_ok=True)
    key = os.urandom(32)
    try:
        _write_new(file, base64.b64encode(key).decode("ascii") + "\n")
    except FileExistsError:
        with open(file, encoding="utf-8") as f:
            key = parse_secret_key(f.read())
    return CliSecretKeys(current=key, source="generated", keys={secret_kid(key): key})


def load_secret_keys(
    env: Mapping[str, str],
    data_dir: str,
    code: Optional[CliSecretCodeKeys] = None,
    allow_generated: bool = False,
) -> CliSecretKeys:
    """The master keys.  Current key, first that is set wins: ``QCLI_SECRETS_KEY``, the file ``QCLI_SECRETS_KEY_FILE``, the host's ``code.key``,
    ``<data_dir>/secrets.key`` (created with a new key when ``allow_generated``), else ``none``.  A key that is set but malformed raises
    ``ValueError``.  Previous keys: ``QCLI_SECRETS_KEY_PREVIOUS`` (comma-separated) and ``code.previous_keys``."""
    keys: dict[str, bytes] = {}
    current: Optional[bytes] = None
    source: CliSecretKeySource = "none"
    env_key = (env.get("QCLI_SECRETS_KEY") or "").strip()
    env_file = (env.get("QCLI_SECRETS_KEY_FILE") or "").strip()
    generated_file = os.path.join(data_dir, "secrets.key")
    if env_key:
        try:
            current = parse_secret_key(env_key)
        except ValueError as err:
            raise ValueError(f"QCLI_SECRETS_KEY: {err}") from None
        source = "env"
    elif env_file:
        try:
            with open(env_file, encoding="utf-8") as f:
                text = f.read()
        except OSError as err:
            raise ValueError(f"QCLI_SECRETS_KEY_FILE {env_file} cannot be read: {err}") from None
        try:
            current = parse_secret_key(text)
        except ValueError as err:
            raise ValueError(f"QCLI_SECRETS_KEY_FILE {env_file}: {err}") from None
        source = "file"
    elif code is not None and code.key is not None:
        current = _key_of(code.key)
        source = "code"
    elif os.path.exists(generated_file):
        try:
            with open(generated_file, encoding="utf-8") as f:
                current = parse_secret_key(f.read())
        except ValueError as err:
            raise ValueError(f"{generated_file}: {err}") from None
        source = "generated"
    elif allow_generated:
        current = os.urandom(32)
        os.makedirs(data_dir, exist_ok=True)
        with open(os.open(generated_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            f.write(base64.b64encode(current).decode("ascii") + "\n")
        os.chmod(generated_file, 0o600)
        source = "generated"
    if current is not None:
        keys[secret_kid(current)] = current
    previous: list[Union[str, bytes]] = [p.strip() for p in (env.get("QCLI_SECRETS_KEY_PREVIOUS") or "").split(",") if p.strip()]
    previous.extend(code.previous_keys if code is not None else ())
    for value in previous:
        key = _key_of(value)
        keys.setdefault(secret_kid(key), key)
    return CliSecretKeys(current=current, source=source, keys=keys)

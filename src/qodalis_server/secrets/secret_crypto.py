"""The secrets envelope: AES-256-GCM, a random data key per secret wrapped under the master key.  Same bytes as the Node and .NET servers
(``base64(iv12 | ciphertext | tag16)``, AAD ``qcli-secret-key:<name>`` and ``qcli-secret:<name>:<version>``: frozen, see ``_WRAP_AAD_PREFIX``)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from qodalis_server_abstractions import QdSecretRecord, SecretUnreadableError

#: Random bytes; tests inject a fixed one.  Draw order of :func:`seal_secret`: data key (32), wrap IV (12), value IV (12).
SecretRandom = Callable[[int], bytes]

_IV_BYTES = 12
_TAG_BYTES = 16


def secret_kid(key: bytes) -> str:
    """The key's id: the first 16 hex characters of its SHA-256."""
    return hashlib.sha256(key).hexdigest()[:16]


#: FROZEN (rename to qd, 3.1.0): the authenticated data of every stored secret value and wrapped key.  These bytes are part of
#: what AES-GCM verifies when a vault written by 3.0.0 or earlier is read (and by the Node and .NET servers: shared vectors), so
#: they keep the old product prefix.  Changing them makes every stored secret unreadable.  Allow-listed in scripts/check-names.allow.
_WRAP_AAD_PREFIX = "qcli-secret-key:"
_VALUE_AAD_PREFIX = "qcli-secret:"


def _wrap_aad(name: str) -> bytes:
    return f"{_WRAP_AAD_PREFIX}{name}".encode("utf-8")


def _value_aad(name: str, version: int) -> bytes:
    return f"{_VALUE_AAD_PREFIX}{name}:{version}".encode("utf-8")


def utf8(value: str) -> bytes:
    """The UTF-8 bytes of a text; a lone surrogate becomes U+FFFD, as Node's ``Buffer.from(value, 'utf8')`` does."""
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError:
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace").encode("utf-8")


def _encrypt(plain: bytes, key: bytes, aad: bytes, iv: bytes) -> str:
    """AES-256-GCM to ``base64(iv12 | ciphertext | tag16)``."""
    return base64.b64encode(iv + AESGCM(key).encrypt(iv, plain, aad)).decode("ascii")


def _decrypt(text: str, key: bytes, aad: bytes) -> Optional[bytes]:
    """The reverse; ``None`` when the text is malformed or fails authentication."""
    try:
        raw = base64.b64decode(text.encode("ascii"), validate=False)
    except (binascii.Error, UnicodeEncodeError, ValueError):
        return None
    if len(raw) < _IV_BYTES + _TAG_BYTES:
        return None
    try:
        return AESGCM(key).decrypt(raw[:_IV_BYTES], raw[_IV_BYTES:], aad)
    except (InvalidTag, ValueError):
        return None


@dataclass
class SealedSecret:
    """What :func:`seal_secret` makes: the key id and the two envelopes."""

    kid: str
    wrapped_key: str
    value: str


def seal_secret(name: str, version: int, value: str, master_key: bytes, random: SecretRandom = os.urandom) -> SealedSecret:
    """Seals a value: a random data key wrapped under the master key, the value under the data key.  ``name`` is the record's key (``name@environment`` for an environment record)."""
    data_key = random(32)
    wrapped = _encrypt(data_key, master_key, _wrap_aad(name), random(_IV_BYTES))
    return SealedSecret(secret_kid(master_key), wrapped, _encrypt(utf8(value), data_key, _value_aad(name, version), random(_IV_BYTES)))


def _aad_name(record: Any) -> str:
    """The name in the AAD of a record: its key, so an environment record never opens as the base or as another environment (spec 1b.6)."""
    environment = getattr(record, "environment", None)
    return f"{record.name}@{environment}" if environment else record.name


def _unwrap(record: QdSecretRecord, keys: Mapping[str, bytes]) -> bytes:
    """The data key of a record; raises :class:`SecretUnreadableError`."""
    master = keys.get(record.kid)
    if master is None:
        raise SecretUnreadableError("unknown_key", record.kid)
    data_key = _decrypt(record.wrapped_key, master, _wrap_aad(_aad_name(record)))
    if data_key is None or len(data_key) != 32:
        raise SecretUnreadableError("tampered", record.kid)
    return data_key


def open_secret(record: QdSecretRecord, keys: Mapping[str, bytes]) -> str:
    """Opens a record with the keys known (by kid); raises :class:`SecretUnreadableError`."""
    data_key = _unwrap(record, keys)
    plain = _decrypt(record.value, data_key, _value_aad(_aad_name(record), record.version))
    if plain is None:
        raise SecretUnreadableError("tampered", record.kid)
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError:
        return plain.decode("utf-8", "replace")


def rewrap_secret(record: QdSecretRecord, keys: Mapping[str, bytes], master_key: bytes, random: SecretRandom = os.urandom) -> QdSecretRecord:
    """Wraps the record's data key under the current master key; the ``value`` field is not touched.  Draws one IV (12 bytes)."""
    data_key = _unwrap(record, keys)
    return replace(record, kid=secret_kid(master_key), wrapped_key=_encrypt(data_key, master_key, _wrap_aad(_aad_name(record)), random(_IV_BYTES)))

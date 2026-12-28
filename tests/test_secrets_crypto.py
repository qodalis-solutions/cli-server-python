"""The secrets envelope: AES-256-GCM, a data key per secret wrapped under the master key, AAD bound to the name and version, previous keys and rewrap,
tampering, key parsing.  The ``crypto`` section of the shared vectors fixes the bytes the three servers must reproduce (the file is copied byte for byte from
the contract folder; a case that fails is reported, never edited)."""

from __future__ import annotations

import base64
import json
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from qodalis_cli.secrets.secret_crypto import open_secret, rewrap_secret, seal_secret, secret_kid
from qodalis_cli.secrets.secret_key import CliSecretCodeKeys, load_secret_keys, parse_secret_key
from qodalis_cli_server_abstractions import CliSecretRecord, SecretUnreadableError

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-28-connections-and-secrets-vectors.json").read_text(encoding="utf-8"))
CRYPTO = VECTORS["crypto"]
MASTER_KEY = bytes.fromhex(CRYPTO["masterKey"])
PREVIOUS_KEY = bytes.fromhex(CRYPTO["previousKey"])
KEYS = {secret_kid(MASTER_KEY): MASTER_KEY, secret_kid(PREVIOUS_KEY): PREVIOUS_KEY}


def fixed(*chunks: str):
    """A random source that hands out the given chunks in order."""
    queue = [bytes.fromhex(c) for c in chunks]

    def random(n: int) -> bytes:
        nxt = queue.pop(0) if queue else None
        if nxt is None or len(nxt) != n:
            raise AssertionError(f"unexpected random request of {n} bytes")
        return nxt

    return random


def record(**over) -> CliSecretRecord:
    sealed = seal_secret("db:password", 3, "hunter2 hunter2", MASTER_KEY)
    base = CliSecretRecord(
        name="db:password", owner=None, managed=False, version=3, created_at="a", updated_at="b", rotated_at="c",
        kid=sealed.kid, wrapped_key=sealed.wrapped_key, value=sealed.value,
    )
    return replace(base, **over)


def test_seals_and_opens_a_value():
    sealed = seal_secret("db:password", 3, "hunter2 \u00e9\U0001F600", MASTER_KEY)
    assert sealed.kid == secret_kid(MASTER_KEY)
    assert "hunter2" not in sealed.value
    rec = CliSecretRecord(name="db:password", owner=None, managed=False, version=3, created_at="", updated_at="", rotated_at="", kid=sealed.kid,
                          wrapped_key=sealed.wrapped_key, value=sealed.value)
    assert open_secret(rec, KEYS) == "hunter2 \u00e9\U0001F600"


def test_the_same_input_with_an_injected_random_gives_the_vectors_bytes():
    assert len(CRYPTO["records"]) >= 3
    for r in CRYPTO["records"]:
        sealed = seal_secret(r["name"], r["version"], r["plain"], bytes.fromhex(r["masterKey"]), fixed(r["dataKey"], r["wrapIv"], r["valueIv"]))
        assert (sealed.kid, sealed.wrapped_key, sealed.value) == (r["kid"], r["wrappedKey"], r["value"])
        # and the stored record opens to the plain text
        stored = CliSecretRecord(name=r["name"], owner=None, managed=False, version=r["version"], created_at="", updated_at="", rotated_at="",
                                 kid=r["kid"], wrapped_key=r["wrappedKey"], value=r["value"])
        assert open_secret(stored, KEYS) == r["plain"]
    assert any(r["plain"] == "" for r in CRYPTO["records"])
    assert any(any(ord(ch) > 127 for ch in r["plain"]) for r in CRYPTO["records"])
    assert any(r["masterKey"] == CRYPTO["previousKey"] for r in CRYPTO["records"])


def test_a_record_under_a_previous_key_opens_and_rewrap_moves_it_to_the_current_kid_without_changing_the_value_field():
    sealed = seal_secret("db:password", 3, "old secret", PREVIOUS_KEY)
    old = record(kid=sealed.kid, wrapped_key=sealed.wrapped_key, value=sealed.value)
    assert old.kid == secret_kid(PREVIOUS_KEY)
    moved = rewrap_secret(old, KEYS, MASTER_KEY)
    assert moved.kid == secret_kid(MASTER_KEY)
    assert moved.value == old.value
    assert moved.wrapped_key != old.wrapped_key
    assert moved.version == old.version
    assert open_secret(moved, KEYS) == "old secret"
    # the vector: rewrap with injected IV
    v = CRYPTO["rewrap"]
    source = next(r for r in CRYPTO["records"] if r["name"] == v["name"])
    rewrapped = rewrap_secret(
        replace(record(), name=source["name"], version=source["version"], kid=source["kid"], wrapped_key=source["wrappedKey"], value=source["value"]),
        KEYS, MASTER_KEY, fixed(v["iv"]),
    )
    assert rewrapped.kid == v["kid"]
    assert rewrapped.wrapped_key == v["wrappedKey"]
    assert rewrapped.value == source["value"]


def test_a_flipped_byte_in_value_or_wrapped_key_throws_tampered():
    r = record()

    def flip(text: str) -> str:
        raw = bytearray(base64.b64decode(text))
        raw[20] ^= 1
        return base64.b64encode(bytes(raw)).decode("ascii")

    for bad in ({"value": flip(r.value)}, {"wrapped_key": flip(r.wrapped_key)}, {"value": "AAAA"}):
        with pytest.raises(SecretUnreadableError) as err:
            open_secret(replace(r, **bad), KEYS)
        assert err.value.reason == "tampered"


def test_an_unknown_kid_throws_unknown_key_with_the_kid():
    other = bytes([7]) * 32
    sealed = seal_secret("db:password", 3, "x", other)
    r = record(kid=sealed.kid, wrapped_key=sealed.wrapped_key, value=sealed.value)
    with pytest.raises(SecretUnreadableError) as err:
        open_secret(r, KEYS)
    assert err.value.reason == "unknown_key"
    assert err.value.kid == secret_kid(other)


def test_a_record_moved_to_another_name_does_not_open():
    r = record()
    with pytest.raises(SecretUnreadableError):
        open_secret(replace(r, name="db:other"), KEYS)
    with pytest.raises(SecretUnreadableError):
        open_secret(replace(r, version=4), KEYS)


def test_parse_secret_key_accepts_base64_base64url_and_hex_of_32_bytes_and_refuses_31_bytes_and_a_passphrase():
    key = bytes(0xF0 + (i % 16) for i in range(32))
    assert parse_secret_key(key.hex()) == key
    assert parse_secret_key(base64.b64encode(key).decode()) == key
    assert parse_secret_key(base64.urlsafe_b64encode(key).decode().rstrip("=")) == key
    assert parse_secret_key(f"  {key.hex()}\n") == key
    for bad in (base64.b64encode(key[:31]).decode(), key[:31].hex(), "correct horse battery staple", ""):
        with pytest.raises(ValueError):
            parse_secret_key(bad)


def _hex(b: int) -> str:
    return (bytes([b]) * 32).hex()


def test_load_secret_keys_takes_the_env_key_before_the_key_file_the_code_key_and_the_generated_file(tmp_path):
    key_file = tmp_path / "k"
    key_file.write_text(_hex(2))
    env = {"QCLI_SECRETS_KEY": _hex(1), "QCLI_SECRETS_KEY_FILE": str(key_file)}
    assert load_secret_keys(env, str(tmp_path), CliSecretCodeKeys(key=_hex(3)), allow_generated=True).current == bytes([1]) * 32
    second = load_secret_keys({"QCLI_SECRETS_KEY_FILE": str(key_file)}, str(tmp_path), CliSecretCodeKeys(key=_hex(3)), allow_generated=True)
    assert second.source == "file"
    assert second.current == bytes([2]) * 32
    third = load_secret_keys({}, str(tmp_path), CliSecretCodeKeys(key=bytes([3]) * 32), allow_generated=True)
    assert third.source == "code"


def test_load_secret_keys_generates_secrets_key_mode_0600_once_and_reuses_it_and_refuses_to_when_not_allowed(tmp_path):
    none = load_secret_keys({}, str(tmp_path), allow_generated=False)
    assert (none.source, none.current) == ("none", None)
    assert not (tmp_path / "secrets.key").exists()
    first = load_secret_keys({}, str(tmp_path), allow_generated=True)
    assert first.source == "generated"
    assert stat.S_IMODE(os.stat(tmp_path / "secrets.key").st_mode) == 0o600
    again = load_secret_keys({}, str(tmp_path), allow_generated=False)
    assert again.source == "generated"
    assert again.current == first.current


def test_a_malformed_key_stops_the_load_and_previous_keys_are_listed_by_kid(tmp_path):
    with pytest.raises(ValueError, match="QCLI_SECRETS_KEY"):
        load_secret_keys({"QCLI_SECRETS_KEY": "nope"}, str(tmp_path), allow_generated=True)
    keys = load_secret_keys(
        {"QCLI_SECRETS_KEY": _hex(1), "QCLI_SECRETS_KEY_PREVIOUS": f"{_hex(2)}, {_hex(3)}"}, str(tmp_path),
        CliSecretCodeKeys(previous_keys=[bytes([4]) * 32]), allow_generated=False,
    )
    assert sorted(keys.keys) == sorted(secret_kid(bytes([b]) * 32) for b in (1, 2, 3, 4))

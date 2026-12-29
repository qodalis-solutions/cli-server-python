"""The import grammar and the encrypted export file of the vault (spec 1b.7), pure parts.  Port of the Node secrets-import / secrets-export fixture tests."""

from __future__ import annotations

import base64
import json
from pathlib import Path

from qodalis_server.secrets.secret_transfer import (
    SecretExportFileError,
    entries_of_json,
    import_name,
    open_export_file,
    parse_env,
    seal_export_file,
)

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-28-connections-and-secrets-vectors.json").read_text(encoding="utf-8"))
PARSE = VECTORS["importParse"]
EX = VECTORS["export"]


def test_env_files():
    for c in PARSE["env"]:
        r = parse_env(c["content"])
        assert [[e.key, e.value, e.line] for e in r.entries] == c["entries"], repr(c["content"])
        assert [[e.line, e.reason] for e in r.errors] == c["errors"], repr(c["content"])


def test_json_files():
    for c in PARSE["json"]:
        r = entries_of_json(c["content"])
        assert [[e.key, e.value, e.line] for e in r.entries] == c["entries"], c["content"]
        assert [[e.line, e.reason] for e in r.errors] == c["errors"], c["content"]


def test_names_of_keys():
    for n in PARSE["names"]:
        assert import_name(n["key"], n.get("folder"), n["keepNames"]) == n["name"], n


def test_an_error_carries_the_line_and_a_reason_never_the_text():
    r = parse_env("SECRET_LOOKING_TEXT_WITHOUT_EQUALS")
    assert "SECRET_LOOKING" not in json.dumps([[e.line, e.reason] for e in r.errors])


async def test_sealing_with_the_fixed_salt_and_iv_gives_the_fixed_file():
    file = await seal_export_file(EX["plain"], EX["passphrase"], {"salt": bytes.fromhex(EX["saltHex"]), "iv": bytes.fromhex(EX["ivHex"])})
    assert file == EX["file"]
    doc = json.loads(file)
    assert doc["format"] == 1 and doc["kdf"]["name"] == "pbkdf2-sha256" and doc["kdf"]["iterations"] == 600000
    assert list(doc.keys()) == ["format", "kdf", "iv", "data"]


async def test_the_file_made_by_another_implementation_opens():
    assert await open_export_file(EX["file"], EX["passphrase"]) == EX["plain"]
    assert await open_export_file(json.loads(EX["file"]), EX["passphrase"]) == EX["plain"]


async def test_a_wrong_passphrase_a_changed_byte_another_format_and_rubbish_are_one_error():
    doc = json.loads(EX["file"])

    def flip(b64: str) -> str:
        b = bytearray(base64.b64decode(b64))
        b[len(b) >> 1] ^= 1
        return base64.b64encode(bytes(b)).decode()

    cases = [
        ("wrong passphrase", EX["file"], "not the passphrase"),
        ("changed data", json.dumps({**doc, "data": flip(doc["data"])}), EX["passphrase"]),
        ("changed iv", json.dumps({**doc, "iv": flip(doc["iv"])}), EX["passphrase"]),
        ("changed salt", json.dumps({**doc, "kdf": {**doc["kdf"], "salt": flip(doc["kdf"]["salt"])}}), EX["passphrase"]),
        ("other format", json.dumps({**doc, "format": 2}), EX["passphrase"]),
        ("other iterations", json.dumps({**doc, "kdf": {**doc["kdf"], "iterations": 1000}}), EX["passphrase"]),
        ("rubbish", "not json at all", EX["passphrase"]),
        ("empty", "{}", EX["passphrase"]),
    ]
    messages = set()
    for label, file, passphrase in cases:
        try:
            await open_export_file(file, passphrase)
        except SecretExportFileError as e:
            messages.add(f"{e.code}|{e}")
        else:
            raise AssertionError(label)
    assert messages == {"invalid_export_file|the file cannot be opened: the passphrase is wrong or the file is damaged"}

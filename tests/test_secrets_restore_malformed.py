"""A restore file that is not an export, however it is damaged, answers 400 ``invalid`` with a plain message, never a 500.  Port of the Node
secrets-restore-malformed tests."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import contextmanager

from qodalis_server.secrets.secret_transfer import seal_export_file

from .command_helpers import V1
from .secrets_helpers import rig

PASS = "a-long-passphrase-123"
SALT = "AAAAAAAAAAAAAAAAAAAAAA=="
IV = "AAAAAAAAAAAAAAAA"
DATA = "A" * 32


@contextmanager
def served(tmp_path, n):
    d = tmp_path / f"s{n}"
    d.mkdir()
    with rig(str(d), {"admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"]}) as (_cli, c, t, _a):
        yield lambda url, body: c.post(f"{V1}/secrets{url}", headers={"Authorization": f"Bearer {t['admin']}"}, json=body)


def kdf(**more):
    return {"name": "pbkdf2-sha256", "iterations": 1000, "salt": SALT, **more}


SHAPES = [
    ("plain text", "this is not a file"),
    ("empty text", " "),
    ("truncated json", '{"format":1,"kdf":{"name":"pbkdf2-sha256","iterations":600000,"salt":"AAAA"},"iv":"AAAA","da'),
    ("wrong magic", '{"format":9,"kdf":{"name":"pbkdf2-sha256","iterations":600000,"salt":"AAAA"},"iv":"AAAA","data":"AAAA"}'),
    ("json of another shape (array)", "[1,2,3]"),
    ("json of another shape (null)", "null"),
    ("json of another shape (number)", "42"),
    ("json of another shape (object)", '{"hello":"world"}'),
    ("object file without its parts", {"format": 1}),
    ("object file with parts of the wrong type", {"format": 1, "kdf": "x", "iv": 5, "data": {}}),
    ("object file with a kdf of another kind", {"format": 1, "kdf": {"name": "scrypt", "iterations": 1, "salt": "AAAA"}, "iv": "AAAA", "data": "AAAA"}),
    ("absurd iterations", {"format": 1, "kdf": {"name": "pbkdf2-sha256", "iterations": 10**12, "salt": "AAAA"}, "iv": "AAAA", "data": "AAAA"}),
    ("base64 that is not", {"format": 1, "kdf": {"name": "pbkdf2-sha256", "iterations": 1000, "salt": "***"}, "iv": "%%%", "data": "!!!"}),
    ("an array as the file", [1, 2]),
    ("zero iterations", {"format": 1, "kdf": kdf(iterations=0), "iv": IV, "data": DATA}),
    ("negative iterations", {"format": 1, "kdf": kdf(iterations=-5), "iv": IV, "data": DATA}),
    ("fractional iterations", {"format": 1, "kdf": kdf(iterations=1.5), "iv": IV, "data": DATA}),
    ("text iterations", {"format": 1, "kdf": kdf(iterations="many"), "iv": IV, "data": DATA}),
    ("empty parts", {"format": 1, "kdf": kdf(salt=""), "iv": "", "data": ""}),
    ("a data part shorter than the tag", {"format": 1, "kdf": kdf(), "iv": IV, "data": "AAAA"}),
    ("a short iv", {"format": 1, "kdf": kdf(), "iv": "AA", "data": DATA}),
    ("a number as the file", 42),
    ("true as the file", True),
    ("truncated seal text", json.dumps({"format": 1, "kdf": {"name": "pbkdf2-sha256", "iterations": 600000, "salt": SALT}, "iv": IV, "data": DATA}, separators=(",", ":"))[:60]),
]


class TestRestoreWithAFileThatIsNotAnExport:
    def test_answers_400_with_a_plain_message_for_every_shape_on_the_preview_and_on_the_restore(self, tmp_path):
        for n, (what, file) in enumerate(SHAPES):
            # the tries at opening a file are limited per person: one server for each shape
            with served(tmp_path, n) as post:
                for url in ["/restore/preview", "/restore"]:
                    res = post(url, {"file": file, "passphrase": PASS})
                    assert (what, url, res.status_code) == (what, url, 400)
                    assert re.match(r"^(invalid|invalid_export_file)$", res.json()["code"]), (what, url, res.text)
                    assert isinstance(res.json()["error"], str)
                    assert not re.search(r"undefined|TypeError|SyntaxError|at ", res.json()["error"]), (what, url, res.text)

    def test_a_well_sealed_file_whose_plain_text_is_not_an_export_is_a_400_too(self, tmp_path):
        for n, plain in enumerate(["not json", "[]", '{"format":2,"items":[]}', '{"format":1}', '{"format":1,"items":"x"}']):
            file = asyncio.run(seal_export_file(plain, PASS))
            with served(tmp_path, n) as post:
                for url in ["/restore/preview", "/restore"]:
                    assert (plain, url, post(url, {"file": file, "passphrase": PASS}).status_code) == (plain, url, 400)

    def test_records_of_a_well_sealed_file_that_are_not_secrets_are_rows_that_cannot_be_written_or_400_never_a_500(self, tmp_path):
        ok = {"value": "some-value-123"}
        items = [
            {"name": "ok", "fields": 5}, {"name": "ok", "fields": [1]}, {"name": "ok", "fields": {"value": 5}}, {"name": "ok", "fields": None},
            {"name": "ok", "type": "nonsense", "fields": ok}, {"name": "ok", "type": 5, "fields": ok}, {"name": "ok", "environment": 5, "fields": ok},
            {"name": "ok", "environment": {}, "fields": ok}, {"name": "ok", "environment": "Not Valid", "fields": ok}, {"name": "../x", "fields": ok},
            {"name": "a@b", "fields": ok}, {"name": "x" * 300, "fields": ok}, {"name": "ok", "description": 5, "fields": ok}, {"name": "ok", "owner": [], "fields": ok},
            {"name": "ok", "expiresAt": "tomorrow-ish", "fields": ok}, {"name": "ok", "expiresAt": 5, "fields": ok}, {"name": "ok", "rotateEveryDays": "weekly", "fields": ok},
            {"name": "ok", "onExpiry": "explode", "fields": ok}, {"name": "ok", "type": "login", "fields": {"username": 5, "password": {}}},
            {"name": "ok", "type": "keyvalue", "fields": {"": "x"}}, {"name": "ok", "type": "text", "fields": {"value": "x" * 2_000_000}},
        ]
        for n, item in enumerate(items):
            file = asyncio.run(seal_export_file(json.dumps({"format": 1, "items": [item]}), PASS))
            with served(tmp_path, n) as post:
                for url in ["/restore/preview", "/restore"]:
                    res = post(url, {"file": file, "passphrase": PASS})
                    assert res.status_code < 500, (json.dumps(item)[:80], url, res.status_code, res.text[:200])

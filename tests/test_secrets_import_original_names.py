"""An import renames keys (lower case, ``_`` as ``-``) unless ``keepNames``: the preview says so beside every name that changed, nothing is renamed silently."""

from __future__ import annotations

from contextlib import contextmanager

from .command_helpers import V1
from .secrets_helpers import rig

CONTENT = "DB_PASSWORD=aaaaaaaaaa1\nPlain=bbbbbbbbbb2\nalready-fine=cccccccccc3\n"


@contextmanager
def served(tmp_path):
    with rig(str(tmp_path), {"writer": ["secrets:read", "secrets:write", "commands:execute"]}) as (_cli, c, t, _audit):
        yield lambda url, body: c.post(f"{V1}/secrets{url}", headers={"Authorization": f"Bearer {t['writer']}"}, json=body)


class TestTheOriginalNameOfAnImportedKey:
    def test_the_preview_says_what_each_key_became_when_it_differs_and_only_then(self, tmp_path):
        with served(tmp_path) as post:
            res = post("/import/preview", {"format": "env", "content": CONTENT, "folder": "app"})
            assert res.status_code == 200
            assert [[r["name"], r.get("originalName")] for r in res.json()["items"]] == [
                ["app/db-password", "DB_PASSWORD"], ["app/plain", "Plain"], ["app/already-fine", None],
            ]
            assert list(res.json()["items"][0]) == ["name", "originalName", "action", "type", "fields"]

    def test_with_keep_names_nothing_differs(self, tmp_path):
        with served(tmp_path) as post:
            res = post("/import/preview", {"format": "env", "content": CONTENT, "keepNames": True})
            assert all("originalName" not in r for r in res.json()["items"])

    def test_rows_that_clash_after_the_rename_and_the_written_result_keep_the_original_too(self, tmp_path):
        with served(tmp_path) as post:
            clash = post("/import/preview", {"format": "env", "content": "A_B=aaaaaaaaaa1\nA-B=bbbbbbbbbb2\n"})
            assert [[r["action"], r.get("originalName")] for r in clash.json()["items"]] == [["create", "A_B"], ["invalid", None]]
            done = post("/import", {"format": "env", "content": CONTENT})
            assert next(i for i in done.json()["items"] if i["name"] == "db-password")["originalName"] == "DB_PASSWORD"

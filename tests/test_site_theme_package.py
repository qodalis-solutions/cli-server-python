"""The theme package reader and the block pack check against the engine's vectors (tests/fixtures/site/site-theme/packages.json and packs.json)."""

from __future__ import annotations

import base64
import json
import pathlib

import pytest

from qodalis_server_site.theme_package import check_block_pack, read_theme_package

D = pathlib.Path(__file__).parent / "fixtures" / "site" / "site-theme"
PACKAGES = json.loads((D / "packages.json").read_text(encoding="utf-8"))
PACKS = json.loads((D / "packs.json").read_text(encoding="utf-8"))


def to_file(f: dict) -> dict:
    return {"path": f["path"], "content": base64.b64decode(f["base64"]) if f.get("base64") is not None else f["text"]}


def apply_changes(base: list, changes: list) -> list:
    files = [dict(f) for f in base]
    for ch in changes:
        if ch.get("delete"):
            files = [f for f in files if f["path"] != ch["path"]]
        elif not ch.get("append") and any(f["path"] == ch["path"] for f in files):
            files = [({"path": ch["path"], "text": ch.get("text"), "base64": ch.get("base64")} if f["path"] == ch["path"] else f) for f in files]
        else:
            files.append({"path": ch["path"], "text": ch.get("text"), "base64": ch.get("base64")})
    return [to_file(f) for f in files]


def pairs(items: list) -> list:
    return sorted({f"{i['path']} {i['code']}" for i in items})


@pytest.mark.parametrize("case", PACKAGES["cases"], ids=[c["name"] for c in PACKAGES["cases"]])
def test_package(case):
    r = read_theme_package(apply_changes(PACKAGES["base"], case["changes"]))
    assert pairs(r["errors"]) == pairs(case["errors"])
    if case.get("warnings") is not None:
        assert pairs(r["warnings"]) == pairs(case["warnings"])
    assert (r["theme"] is None) == (len(case["errors"]) > 0)


@pytest.mark.parametrize("case", PACKS, ids=[c["name"] for c in PACKS])
def test_pack(case):
    pack = dict(case["pack"])
    pack["files"] = [{"path": f["path"], "content": base64.b64decode(f["base64"]) if f.get("base64") is not None else f["content"]} if isinstance(f, dict) and ("base64" in f or "content" in f) else f for f in pack.get("files", [])]
    assert [e["code"] for e in check_block_pack(pack)["errors"]] == case["errors"]

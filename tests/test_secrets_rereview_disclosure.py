"""Re-review findings 2 and 6: every secrets command tells a person who is not an administrator what its route tells them and nothing more.  One table: each
command and its route run as the same person for a hidden secret, a name that is not there (under a hidden folder and under an open one) and a visible
secret; the answers are compared with each other and with the route's.  Ported from cli-server-node ``src/__tests__/secrets-rereview-disclosure.test.ts``."""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

import pytest

from .command_helpers import V1, run_command
from .secrets_helpers import rig as base_rig
from .secrets_mount_helpers import FakeBackend

USERS = {
    "cw": ["secrets:read", "secrets:write", "commands:execute"],
    "rv": ["secrets:read", "secrets:reveal", "commands:execute"],
    "adm": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
}


def bearer(t: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {t}"}


class Rig:
    def __init__(self, cli: Any, client: Any, tokens: dict[str, str], data_dir: str) -> None:
        self.cli, self.client, self.tokens, self.data_dir = cli, client, tokens, data_dir

    def sec(self, method: str, url: str, who: str, body: Any = None):
        return self.client.request(method.upper(), f"{V1}/secrets{url}", headers=bearer(self.tokens[who]), **({} if body is None else {"json": body}))

    def run(self, line: str, who: str):
        return run_command(self.client, self.cli, line, self.tokens[who])


@contextmanager
def rig(tmp_path: Any, tag: str = "r") -> Iterator[Rig]:
    data_dir = str(tmp_path / tag)
    os.makedirs(data_dir, exist_ok=True)
    with base_rig(data_dir, USERS) as (cli, client, tokens, _audit):
        cli.builder.add_secret_backend(FakeBackend(versions=False))
        r = Rig(cli, client, tokens, data_dir)
        assert r.sec("put", "/prod/db", "adm", {"value": "hidden-prod-db-password-1"}).status_code == 201
        assert r.sec("put", "/open/shared", "adm", {"value": "open-shared-password-22"}).status_code == 201
        assert r.sec("put", "/open/cut", "adm", {"value": "cut-off-secret-value-4"}).status_code == 201
        assert r.sec("put", "/open/ruled", "adm", {"value": "ruled-secret-password-3"}).status_code == 201
        assert r.sec("put", "/-/folders/prod", "adm", {"description": "the hidden folder", "rules": [{"subject": {"kind": "group", "id": "readers"}, "actions": ["read"]}]}).status_code == 200
        assert r.sec("put", "/-/folders/open", "adm", {"rules": [{"subject": {"kind": "group", "id": "cws"}, "actions": ["read", "write", "use"]}]}).status_code == 200
        assert r.sec("put", "/open/ruled/-/rules", "adm", {"rules": [{"subject": {"kind": "group", "id": "cws"}, "actions": ["read"]}]}).status_code == 200
        assert r.sec("put", "/open/cut/-/rules", "adm", {"rules": [{"subject": {"kind": "group", "id": "others"}, "actions": ["read"]}], "inherit": False}).status_code == 200
        mount = lambda id_, path, address: r.sec("post", "/-/mounts", "adm", {"id": id_, "path": path, "backend": "fake", "settings": {"address": address, "token": "tok-0001-secret"}})  # noqa: E731
        assert mount("hidden-mount", "prod/vault", "https://vault.internal").status_code == 201
        assert mount("open-mount", "open/vault", "https://open.internal").status_code == 201
        os.makedirs(os.path.join(data_dir, "secrets-input"), exist_ok=True)
        with open(os.path.join(data_dir, "secrets-input", "rows.json"), "w", encoding="utf-8") as f:
            json.dump({"prod/db": "x-value-12345", "prod/nope": "y-value-12345", "open/new": "z-value-12345", "open/cut": "w-value-12345", "open/shared": "open-shared-password-22"}, f)
        yield r


Seen = dict


def of_route(res: Any) -> Seen:
    """What a route disclosed: its class and, for an answer, its body."""
    try:
        body = res.json()
    except ValueError:
        body = None
    code = res.status_code
    return {"kind": "not_found" if code == 404 else "forbidden" if code == 403 else "ok" if code < 300 else "other", "body": body}


def of_command(res: Any) -> Seen:
    """What a command disclosed: its class and, for an answer, its JSON (or its text when it prints no JSON)."""
    if res.exit_code == 0:
        for line in res.text.split("\n"):
            try:
                return {"kind": "ok", "body": json.loads(line), "text": res.text}
            except ValueError:
                continue
        return {"kind": "ok", "text": res.text}
    text = res.text
    return {"kind": "not_found" if re.search(r"no (secret|folder)", text) else "forbidden" if re.search(r"you may not|needs secrets", text) else "other", "text": text}


def unlabelled(value: Any) -> str:
    """The routes name the subjects of rules (a read-only ``label``), the commands print ids: the same rules otherwise."""
    return re.sub(r',"label":"[^"]*"', "", json.dumps(value, separators=(",", ":")))


def scrub(value: Any, name: str) -> str:
    return unlabelled(value).replace(name, "<NAME>")


NAMES = {"hidden": "prod/db", "missingHidden": "prod/nope", "missingOpen": "open/nope", "visible": "open/shared"}


def _g(d: Any, key: str) -> Any:
    return d.get(key) if isinstance(d, dict) else None


READS: list[tuple[str, Callable[[str], str], Callable[[str], str], Optional[Callable[[Seen], Any]]]] = [
    ("versions", lambda n: f"/{n}/-/versions", lambda n: f"secrets versions {n} --json", None),
    ("activity", lambda n: f"/{n}/-/activity", lambda n: f"secrets activity {n} --json", None),
    ("access", lambda n: f"/{n}/-/access", lambda n: f"secrets access {n} --json", lambda s: _g(s.get("body"), "rules")),
    ("access check", lambda n: f"/-/access/check?name={n}&subject=group:cws&action=read", lambda n: f"secrets access {n} --check group:cws --action read --json",
     lambda s: {"allowed": _g(s.get("body"), "allowed"), "effective": _g(s.get("body"), "effective"), "rules": _g(s.get("body"), "rules")}),
    ("rules", lambda n: f"/{n}/-/access", lambda n: f"secrets rules {n} --json", lambda s: _g(s.get("body"), "rules")),
]


@pytest.mark.parametrize("pair", READS, ids=[p[0] for p in READS])
def test_a_read_command_and_its_route_disclose_the_same_and_a_hidden_name_looks_like_a_missing_one(tmp_path, pair):
    pid, route_of, command_of, pick = pair
    with rig(tmp_path) as r:
        seen: dict[str, dict[str, Seen]] = {}
        for label, name in NAMES.items():
            route = of_route(r.sec("get", route_of(name), "cw"))
            command = of_command(r.run(command_of(name), "cw"))
            seen[label] = {"route": route, "command": command}
            assert command["kind"] == route["kind"], f"{pid} {label}: {command} / {route}"
            if route["kind"] == "ok" and pick:
                assert scrub(pick(command), name) == scrub(pick(route), name), f"{pid} {label}"
        assert seen["hidden"]["command"]["kind"] == seen["missingHidden"]["command"]["kind"]
        assert scrub(seen["hidden"]["command"].get("text"), NAMES["hidden"]) == scrub(seen["missingHidden"]["command"].get("text"), NAMES["missingHidden"])
        assert seen["hidden"]["route"]["kind"] == seen["missingHidden"]["route"]["kind"]
        for label in ("hidden", "missingHidden"):
            everything = json.dumps(seen[label])
            assert '"prod"' not in everything, f"{pid} {label}"
            assert "readers" not in everything, f"{pid} {label}"


WRITE_NAMES = {"hidden": "prod/db", "missingHidden": "prod/nope", "missingOpen": "open/nope", "cut": "open/cut"}
WRITES: list[tuple[str, Optional[str], Callable[[str], tuple[str, str, Any]], Callable[[str], str]]] = [
    ("set", None, lambda n: ("put", f"/{n}", {"value": "a-new-value-12345"}), lambda n: f"secrets set {n} --value a-new-value-12345"),
    ("rm", None, lambda n: ("delete", f"/{n}", None), lambda n: f"secrets rm {n}"),
    ("rotate", None, lambda n: ("post", f"/{n}/-/rotate", {"value": "a-new-value-12345"}), lambda n: f"secrets rotate {n} --value a-new-value-12345"),
    ("restore", None, lambda n: ("post", f"/{n}/-/versions/1/restore", {}), lambda n: f"secrets restore {n} --version 1"),
    ("rules-set", None, lambda n: ("put", f"/{n}/-/rules", {"rules": []}), lambda n: f"secrets rules-set {n} --clear"),
    ("reveal", "rv", lambda n: ("post", f"/{n}/-/reveal", {"reason": "testing the disclosure"}), lambda n: f"secrets reveal {n} --reason testing-the-disclosure"),
]


@pytest.mark.parametrize("write", WRITES, ids=[w[0] for w in WRITES])
def test_a_changing_or_revealing_command_and_its_route_answer_alike_for_a_hidden_and_a_missing_name(tmp_path, write):
    wid, as_, route_of, command_of = write
    who = as_ or "cw"
    kinds: dict[str, dict[str, Seen]] = {}
    for label, name in WRITE_NAMES.items():
        # a fresh vault for each, so a change made by one does not show in the other
        with rig(tmp_path, f"a-{wid}-{label}") as a:
            method, url, body = route_of(name)
            route = of_route(a.sec(method, url, who, body))
        with rig(tmp_path, f"b-{wid}-{label}") as b:
            command = of_command(b.run(command_of(name), who))
        kinds[label] = {"route": route, "command": command}
        assert command["kind"] == route["kind"], f"{wid} {label}: {command.get('text')} / {json.dumps(route['body'])}"
    assert kinds["hidden"]["command"]["kind"] == kinds["missingHidden"]["command"]["kind"]
    assert scrub(kinds["hidden"]["command"].get("text"), NAMES["hidden"]) == scrub(kinds["missingHidden"]["command"].get("text"), NAMES["missingHidden"])
    assert scrub(kinds["hidden"]["route"]["body"], NAMES["hidden"]) == scrub(kinds["missingHidden"]["route"]["body"], NAMES["missingHidden"])


FOLDERS = {"hidden": "prod", "missingHidden": "prod/new", "missingOpen": "open/new"}
FOLDER_CASES: list[tuple[str, Callable[[str], tuple[str, str, Any]], Callable[[str], str]]] = [
    ("folder", lambda f: ("get", f"/-/folders/{f}", None), lambda f: f"secrets folder {f} --json"),
    ("folder-set", lambda f: ("put", f"/-/folders/{f}", {"description": "changed"}), lambda f: f"secrets folder-set {f} --description changed"),
    ("folder-rm", lambda f: ("delete", f"/-/folders/{f}", None), lambda f: f"secrets folder-rm {f}"),
]


@pytest.mark.parametrize("case", FOLDER_CASES, ids=[c[0] for c in FOLDER_CASES])
def test_a_folder_command_and_its_route_answer_alike_for_a_hidden_and_a_missing_folder(tmp_path, case):
    cid, route_of, command_of = case
    seen: dict[str, dict[str, Seen]] = {}
    for label, folder in FOLDERS.items():
        with rig(tmp_path, f"a-{cid}-{label}") as a:
            method, url, body = route_of(folder)
            route = of_route(a.sec(method, url, "cw", body))
        with rig(tmp_path, f"b-{cid}-{label}") as b:
            command = of_command(b.run(command_of(folder), "cw"))
        seen[label] = {"route": route, "command": command}
        assert command["kind"] == route["kind"], f"{cid} {label}: {command.get('text')} / {json.dumps(route['body'])}"
    # a folder is judged like one that is not there, except by someone the folders above let create it (a change of a top-level folder; accepted)
    if cid != "folder-set":
        assert seen["hidden"]["command"]["kind"] == seen["missingHidden"]["command"]["kind"]
    assert "hidden folder" not in scrub(seen["hidden"]["route"]["body"], "prod")


def test_the_commands_without_a_name_show_a_person_only_what_their_routes_show(tmp_path):
    with rig(tmp_path) as r:
        def both(route: str, command: str) -> tuple[Any, Any]:
            return r.sec("get", route, "cw").json(), of_command(r.run(command, "cw")).get("body")

        route, command = both("/status", "secrets status --json")
        assert command["unreadable"] == route["unreadable"]
        route, command = both("", "secrets list --json")
        assert sorted(i["name"] for i in command["items"]) == sorted(i["name"] for i in route["items"])
        route, command = both("/folders", "secrets folders --json")
        assert command == route
        route, command = both("/environments", "secrets envs --json")
        assert command["environments"] == route["known"]
        route, command = both("/-/mounts", "secrets mounts --json")
        assert [m["id"] for m in route["items"]] == ["open-mount"]
        assert [m["id"] for m in command["items"]] == ["open-mount"]
        assert "vault.internal" not in json.dumps(command)
        assert "open.internal" not in json.dumps(command)
        for folder in ("prod", "prod/nope", "open"):
            res = r.sec("get", f"/-/folders/{folder}", "cw")
            cmd = of_command(r.run(f"secrets folder {folder} --json", "cw"))
            assert cmd["kind"] == of_route(res)["kind"], folder
            if res.status_code == 200:
                assert unlabelled(cmd["body"]["rules"]) == unlabelled(res.json()["rules"]), folder


def test_the_import_preview_says_what_the_apply_step_does_and_the_command_and_the_route_preview_alike(tmp_path):
    with rig(tmp_path) as r:
        with open(os.path.join(r.data_dir, "secrets-input", "rows.json"), encoding="utf-8") as f:
            content = f.read()
        body = {"format": "json", "content": content}
        preview = r.sec("post", "/import/preview", "cw", body).json()["items"]
        assert sorted(x["name"] for x in preview) == ["open/cut", "open/new", "open/shared", "prod/db", "prod/nope"]
        via_command = of_command(r.run("secrets import --file rows.json --json", "cw"))["body"]
        assert [[x["name"], x["action"]] for x in via_command["items"]] == [[x["name"], x["action"]] for x in preview]
        for row in [x for x in preview if x["action"] in ("create", "update")]:
            applied = r.sec("post", "/import", "cw", {**body, "names": [row["name"]]})
            assert applied.status_code == 200, f"{row['name']} is previewed as {row['action']}: {applied.text}"

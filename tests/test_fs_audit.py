"""Every route of the filesystem API that changes something writes one audit entry (``fs.*``), without content or tickets (cases
``audit-1`` ... ``audit-6`` of the Node server's ``plugins/filesystem/CONTRACT.md``, ported from ``src/__tests__/fs-audit.test.ts``).

The cases are numbered as the Node tests come: audit-1 write, audit-2 upload, audit-3 mkdir and rename, audit-4 move and copy,
audit-5 delete, audit-6 reads and tickets."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_filesystem.providers.in_memory_provider import InMemoryFileStorageProvider

FS = "/api/qd/fs"


class _Setup:
    def __init__(self) -> None:
        self.audit: list[Any] = []
        self.provider = InMemoryFileStorageProvider()
        self.cli = create_qd_server(QdServerOptions(configure=lambda b: b.set_file_storage_provider(self.provider)))

        async def log(entry: Any) -> None:
            self.audit.append(entry)

        self.cli.builder.set_config_audit_store(SimpleNamespace(log=log))
        self.client = TestClient(self.cli.app)

    def seed(self, path: str, content: str) -> None:
        self.client.portal.call(self.provider.write_file, path, content)

    def mkdir(self, path: str) -> None:
        self.client.portal.call(self.provider.mkdir, path, True)

    @property
    def last(self) -> Any:
        return self.audit[-1]

    def events(self) -> list[str]:
        return [e.event for e in self.audit]


def _setup() -> _Setup:
    s = _Setup()
    s.client.__enter__()
    return s


def _close(s: _Setup) -> None:
    s.client.__exit__(None, None, None)


def test_audit_1_write_fs_write_with_the_path_and_size_never_the_content() -> None:
    s = _setup()
    try:
        r = s.client.put(f"{FS}/write?path=/a.txt", headers={"If-None-Match": "*"}, json={"content": "SECRET-BODY"})
        assert r.status_code == 200, r.text
        assert s.events() == ["fs.write"]
        assert s.last.details == "/a.txt (11 bytes)"
        assert "SECRET-BODY" not in repr([vars(e) if hasattr(e, "__dict__") else e for e in s.audit])
        # a refused write (no precondition) is not audited
        assert s.client.put(f"{FS}/write?path=/a.txt", json={"content": "x"}).status_code == 428
        assert len(s.audit) == 1
    finally:
        _close(s)


def test_audit_2_upload_single_multi_folder_fs_upload_per_call_a_fully_failed_upload_writes_nothing() -> None:
    s = _setup()
    try:
        s.mkdir("/up")
        r = s.client.post(f"{FS}/upload", data={"path": "/one.txt"}, files=[("file", ("one.txt", b"1"))])
        assert r.status_code == 200, r.text
        assert s.last.event == "fs.upload"
        assert s.last.details == "/one.txt (1 bytes)"
        r = s.client.post(
            f"{FS}/upload", data={"path": "/up", "conflict": "fail"},
            files=[("file", ("a.txt", b"a")), ("file", ("b.txt", b"b"))],
        )
        assert r.status_code == 200, r.text
        assert s.last.event == "fs.upload"
        assert "2 of 2 files into /up" in s.last.details
        assert len(s.audit) == 2
        # both exist now: with conflict=fail nothing is stored
        r = s.client.post(f"{FS}/upload", data={"path": "/up", "conflict": "fail"}, files=[("file", ("a.txt", b"a"))])
        assert r.status_code == 409, r.text
        assert len(s.audit) == 2
    finally:
        _close(s)


def test_audit_3_mkdir_and_rename_fs_mkdir_fs_rename() -> None:
    s = _setup()
    try:
        assert s.client.post(f"{FS}/mkdir", json={"path": "/d"}).status_code == 200
        assert (s.last.event, s.last.details) == ("fs.mkdir", "/d")
        s.seed("/d/x.txt", "x")
        assert s.client.post(f"{FS}/rename", json={"path": "/d/x.txt", "name": "y.txt"}).status_code == 200
        assert (s.last.event, s.last.details) == ("fs.rename", "/d/x.txt -> /d/y.txt")
        assert s.client.post(f"{FS}/rename", json={"path": "/d/y.txt", "name": "a/b"}).status_code == 400
        assert s.events() == ["fs.mkdir", "fs.rename"]
    finally:
        _close(s)


def test_audit_4_move_and_copy_batch_one_entry_per_call_that_moved_or_copied_something() -> None:
    s = _setup()
    try:
        s.mkdir("/to")
        s.seed("/m1.txt", "1")
        s.seed("/m2.txt", "2")
        r = s.client.post(f"{FS}/copy", json={"from": ["/m1.txt", "/m2.txt"], "to": "/to"})
        assert r.status_code == 200, r.text
        assert (s.last.event, s.last.details) == ("fs.copy", "2 of 2 into /to: /m1.txt, /m2.txt")
        r = s.client.post(f"{FS}/move", json={"from": ["/m1.txt", "/nope.txt"], "to": "/to", "overwrite": True})
        assert r.status_code == 200, r.text
        assert (s.last.event, s.last.details) == ("fs.move", "1 of 2 into /to: /m1.txt")
        assert s.client.post(f"{FS}/move", json={"from": ["/nope.txt"], "to": "/to"}).status_code == 404
        assert s.events() == ["fs.copy", "fs.move"]
    finally:
        _close(s)


def test_audit_5_delete_delete_rm_and_post_rm_fs_delete() -> None:
    s = _setup()
    try:
        for n in ("1", "2", "3"):
            s.seed(f"/r{n}.txt", n)
        assert s.client.delete(f"{FS}/rm?path=/r1.txt").status_code == 200
        assert (s.last.event, s.last.details) == ("fs.delete", "/r1.txt")
        r = s.client.post(f"{FS}/rm", json={"paths": ["/r2.txt", "/r3.txt", "/missing"]})
        assert r.status_code == 200, r.text
        assert (s.last.event, s.last.details) == ("fs.delete", "2 of 3: /r2.txt, /r3.txt")
        assert s.client.delete(f"{FS}/rm?path=/missing").status_code == 404
        assert len(s.audit) == 2
    finally:
        _close(s)


def test_audit_6_reads_and_tickets_write_no_audit_entry() -> None:
    s = _setup()
    try:
        s.seed("/a.txt", "a")
        assert s.client.get(f"{FS}/ls?path=/").status_code == 200
        assert s.client.get(f"{FS}/download?path=/a.txt").status_code == 200
        assert s.client.post(f"{FS}/ticket").status_code == 200
        assert len(s.audit) == 0
    finally:
        _close(s)


def test_audit_the_details_are_cut_to_500_characters_and_the_actor_is_anonymous_on_an_unprotected_server() -> None:
    s = _setup()
    try:
        long_name = "n" * 200
        s.mkdir("/" + long_name)
        path = f"/{long_name}/{'m' * 200}/{'k' * 200}"
        assert s.client.post(f"{FS}/mkdir", json={"path": path}).status_code == 200
        assert len(s.last.details) == 500
        assert s.last.details.endswith("...")
        assert s.last.details.startswith(path[:497])
        assert s.last.username == "anonymous"
        assert s.last.actor == "anonymous"
    finally:
        _close(s)

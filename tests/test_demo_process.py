"""The demo itself: its own entry (``demo/main.py``) started as a process.  No flow or job source may report an error, and ``hello`` runs to completion
over HTTP, with ``flow:run-completed`` in the events history (contract 24: a faulty file is its own fault, and the demo has none)."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from typing import Any, Optional

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def call(base: str, path: str, token: str = "", method: str = "GET", body: Optional[dict] = None) -> tuple[int, Any]:
    headers = {"content-type": "application/json", **({"authorization": f"Bearer {token}"} if token else {})}
    request = urllib.request.Request(f"{base}{path}", method=method, headers=headers, data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(request, timeout=10) as res:
            return res.status, json.loads(res.read() or b"null")
    except urllib.error.HTTPError as err:
        return err.code, None


def until(what: str, seconds: float, log: list, done) -> Any:
    end = time.time() + seconds
    while True:
        try:
            value = done()
        except Exception:  # noqa: BLE001
            value = None
        if value is not None:
            return value
        if time.time() > end:
            raise AssertionError(f"timed out waiting for {what}:\n{''.join(log)[-3000:]}")
        time.sleep(0.3)


def test_the_demo_process_starts_with_every_source_loaded_without_an_error_and_runs_the_hello_flow_to_completion():
    work = tempfile.mkdtemp(prefix="qcli-demo-proc-")
    port = free_port()
    env = {**os.environ, "PORT": str(port), "HOST": "127.0.0.1", "QCLI_DEMO_DB": os.path.join(work, "demo.sqlite"), "QCLI_DEMO_CONFIG": os.path.join(work, "config.json"),
           "QCLI_DEMO_SQLITE": os.path.join(work, "demo.db"), "QCLI_ALLOWED_HOSTS": "localhost"}
    out = open(os.path.join(work, "out.log"), "w+")
    child = subprocess.Popen([sys.executable, os.path.join(ROOT, "demo", "main.py")], cwd=os.path.join(ROOT, "demo"), env=env, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    log: list[str] = []

    def read_log() -> None:
        out.flush()
        out.seek(0)
        log[:] = [out.read()]

    try:
        base = f"http://localhost:{port}/api/v1/qcli"

        def login() -> Optional[str]:
            status, body = call(base, "/auth/login", method="POST", body={"username": "root", "password": "admin"})
            return body.get("token") if status == 200 and body else None

        try:
            token = until("the demo to start", 90, log, login)
        finally:
            read_log()
        sources = until("the flow sources", 90, log, lambda: (lambda r: r[1] if r[0] == 200 and any(s["id"] == "demo-flows" and s["flows"] >= 10 for s in r[1]) else None)(call(base, "/flows/sources", token)))
        assert [f"{s['id']}: {s['error']}" for s in sources if s.get("error")] == []
        read_log()
        assert "startup failed" not in log[0] and "failed to load" not in log[0].lower()
        hello = until("the hello flow", 60, log, lambda: next((f for f in (call(base, "/flows?size=100", token)[1] or {}).get("items", []) if f["name"] == "hello"), None))
        started = until("the hello run to start", 60, log, lambda: (lambda r: r[1] if r[0] < 300 and r[1] and r[1].get("runId") else None)(call(base, f"/flows/{hello['id']}/run", token, "POST", {})))

        def finished() -> Optional[bool]:
            status = (call(base, f"/flows/runs/{started['runId']}", token)[1] or {}).get("status")
            assert status not in ("failed", "cancelled"), f"the hello run {status}"
            return True if status == "completed" else None

        until("the hello run to complete", 90, log, finished)
        until("flow:run-completed in the history", 30, log, lambda: (lambda r: r if r[1] and r[1].get("items") else None)(call(base, "/events/history?type=flow:run-completed", token)))
    finally:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait(timeout=10)
        out.close()

"""A fake Docker Engine API for the Docker plugin's tests: an HTTP server on a loopback port (or a unix socket), in a thread
of its own, that answers the routes the plugin calls from the JSON files of ``plugins/docker/fixtures/engine`` (see the README
there: which request maps to which file).  Everything is deterministic: fixed ids, times and sizes.  The only state it keeps
is what a test creates (volumes, networks) and removes, and the requests it received.  The rules are those of the Node
fake (``cli-server-node/src/__tests__/docker/fake-engine.ts``)."""

from __future__ import annotations

import asyncio
import hashlib
import http
import json
import os
import re
import threading
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import parse_qsl, unquote, urlsplit

FIXTURES_DIR = os.path.join(os.path.dirname(__file__), "..", "plugins", "docker", "fixtures")
ENGINE_FIXTURES = os.path.join(FIXTURES_DIR, "engine")
#: The clock of the tests (the fixtures' "now").
FIXTURE_NOW = datetime(2026, 12, 4, 10, 15, 0, tzinfo=timezone.utc)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _json(name: str) -> Any:
    with open(os.path.join(ENGINE_FIXTURES, name), encoding="utf-8") as f:
        return json.load(f)


def _exists(name: str) -> bool:
    return os.path.exists(os.path.join(ENGINE_FIXTURES, name))


def _frame(stream: str, text: str) -> bytes:
    payload = text.encode("utf-8")
    return bytes([2 if stream == "stderr" else 1, 0, 0, 0]) + len(payload).to_bytes(4, "big") + payload


def _compact(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def _epoch(text: str) -> float:
    return datetime.fromisoformat(re.sub(r"\.\d+Z$", "+00:00", text.replace("Z", "+00:00")) if "." in text else text.replace("Z", "+00:00")).timestamp()


class FakeEngine:
    """The fake: ``start()`` / ``close()``, ``endpoint``, the ``requests`` it got and the hooks tests use."""

    def __init__(
        self, socket_path: Optional[str] = None, hang: Optional["re.Pattern[str]"] = None, old_volume_prune: bool = False,
        compose_root: Optional[str] = None, config_files_label: Optional[str] = None,
        container_overrides: Optional[dict[str, dict[str, Any]]] = None, exec_running_polls: int = 0, exec_start_delay: float = 0,
        pull_drops: bool = False, pull_silent: bool = False, long_log_line: int = 0, clone_running: int = 0, stats_delay: float = 0,
        compose_down_marker: Optional[str] = None,
    ) -> None:
        self.socket_path = socket_path
        #: A file the fake compose CLI writes a project name to on ``down``: that project's containers and networks are no longer listed.
        self.compose_down_marker = compose_down_marker
        self.hang = hang
        self.old_volume_prune = old_volume_prune
        #: Serve the ``/srv/`` paths of the compose files named by the labels as ``<compose_root>/``.
        self.compose_root = compose_root
        #: Serve this as the compose files label of every container.
        self.config_files_label = config_files_label
        #: Fields to set on containers by name, in the container list.
        self.container_overrides = container_overrides or {}
        #: The first n ``GET /exec/<id>/json`` answers say ``Running: true``.
        self.exec_running_polls = exec_running_polls
        #: The answer to ``POST /exec/<id>/start`` comes after this many seconds.
        self.exec_start_delay = exec_start_delay
        #: A pull whose connection drops after its first lines (no end of stream).
        self.pull_drops = pull_drops
        #: A pull that sends its first lines and then nothing, ever.
        self.pull_silent = pull_silent
        #: Extra log lines of ``web``: one line of this many characters.
        self.long_log_line = long_log_line
        #: n more running containers (``clone-1`` ... copies of ``toolbox``, with its stats).
        self.clone_running = clone_running
        #: Each stats answer waits this many seconds (``stats_peak`` counts how many wait at once).
        self.stats_delay = stats_delay
        #: How many exec connections the plugin has closed (a session that was left must not stay attached).
        self.exec_sockets_closed = 0
        #: The most stats answers that waited at once.
        self.stats_peak = 0
        self._stats_waiting = 0
        self._exec_polls: dict[str, int] = {}
        self.requests: list[dict[str, Any]] = []
        self.resizes: list[dict[str, str]] = []
        self.stdin: list[str] = []
        self.port = 0
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop: Optional[asyncio.Event] = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._stats_calls: dict[str, int] = {}
        self._execs: dict[str, dict[str, Any]] = {}
        self._exec_count = 0
        self._created_volumes: list[dict[str, Any]] = []
        self._removed_volumes: set[str] = set()
        self._created_networks: list[dict[str, Any]] = []
        self._removed_networks: set[str] = set()
        self._removed_containers: set[str] = set()
        self._stopped_containers: set[str] = set()
        self._followers: list[tuple[str, asyncio.StreamWriter]] = []
        self._event_followers: list[asyncio.StreamWriter] = []
        self._pull_gate: Optional[asyncio.Event] = None

    # -- lifecycle ---------------------------------------------------------------------------------------------------

    @property
    def endpoint(self) -> str:
        """``tcp://127.0.0.1:<port>``, or ``unix://<path>``."""
        return f"unix://{self.socket_path}" if self.socket_path else f"tcp://127.0.0.1:{self.port}"

    def start(self) -> "FakeEngine":
        ready = threading.Event()
        errors: list[BaseException] = []

        def run() -> None:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(self._serve(ready))
            except BaseException as err:  # noqa: BLE001
                errors.append(err)
                ready.set()
            finally:
                loop.close()

        self._thread = threading.Thread(target=run, name="fake-docker-engine", daemon=True)
        self._thread.start()
        ready.wait(10)
        if errors:
            raise errors[0]
        return self

    async def _serve(self, ready: threading.Event) -> None:
        self._stop = asyncio.Event()
        self._pull_gate = asyncio.Event()
        self._pull_gate.set()
        if self.socket_path:
            if os.path.exists(self.socket_path):
                os.remove(self.socket_path)
            server = await asyncio.start_unix_server(self._connection, path=self.socket_path)
        else:
            server = await asyncio.start_server(self._connection, "127.0.0.1", 0)
            self.port = server.sockets[0].getsockname()[1]
        ready.set()
        await self._stop.wait()
        server.close()
        for writer in list(self._writers):
            writer.close()
        await asyncio.sleep(0)
        for task in [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
            task.cancel()
        await asyncio.sleep(0)

    def close(self) -> None:
        if self._loop is not None and self._stop is not None and self._thread is not None and self._thread.is_alive():
            self._loop.call_soon_threadsafe(self._stop.set)
            self._thread.join(5)

    def _call(self, fn: Any) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(fn)

    # -- hooks -------------------------------------------------------------------------------------------------------

    def hold_pulls(self) -> None:
        """Pulls wait (after their first lines) until :meth:`release_pulls`."""
        assert self._pull_gate is not None
        self._call(self._pull_gate.clear)

    def release_pulls(self) -> None:
        assert self._pull_gate is not None
        self._call(self._pull_gate.set)

    def push_log(self, container: str, stream: str, text: str, time: str = "2026-12-04T10:16:00.000000000Z") -> None:
        """A log line for the followers of a container (``logs --follow``)."""

        def send() -> None:
            for name, writer in self._followers:
                if name == container:
                    self._write_chunk(writer, self._log_chunk([{"stream": stream, "time": time, "text": text}], True))

        self._call(send)

    def push_event(self, event: dict[str, Any]) -> None:
        """An event for the followers of ``/events``."""

        def send() -> None:
            for writer in self._event_followers:
                self._write_chunk(writer, _compact(event) + b"\n")

        self._call(send)

    def calls(self, method: str, prefix: str) -> list[dict[str, Any]]:
        """The requests of ``method`` whose path starts with ``prefix``."""
        return [r for r in list(self.requests) if r["method"] == method and r["path"].startswith(prefix)]

    # -- state -------------------------------------------------------------------------------------------------------

    def _containers(self) -> list[dict[str, Any]]:
        base = _json("containers.json")
        toolbox = next(c for c in base if c["Names"][0] == "/toolbox")
        clones = [{**toolbox, "Id": _sha(f"clone:{i + 1}"), "Names": [f"/clone-{i + 1}"]} for i in range(self.clone_running)]
        gone = self._gone_project()
        return [
            {**c, **self.container_overrides.get(c["Names"][0][1:], {})} for c in [*base, *clones]
            if not gone or (c.get("Labels") or {}).get("com.docker.compose.project") != gone
        ]

    def _gone_project(self) -> str:
        """The project the fake compose CLI took down (see ``compose_down_marker``)."""
        marker = self.compose_down_marker
        if marker and os.path.exists(marker):
            with open(marker, encoding="utf-8") as handle:
                return handle.read().strip()
        return ""

    def _find_container(self, ref: str) -> Optional[dict[str, Any]]:
        listing = self._containers()
        for c in listing:
            if c["Names"][0] == f"/{ref}" or c["Id"] == ref:
                return c
        if len(ref) >= 3:
            return next((c for c in listing if c["Id"].startswith(ref)), None)
        return None

    def _networks(self) -> list[dict[str, Any]]:
        gone = self._gone_project()
        return [
            n for n in [*_json("networks.json"), *self._created_networks]
            if n["Name"] not in self._removed_networks and (not gone or (n.get("Labels") or {}).get("com.docker.compose.project") != gone)
        ]

    def _volumes(self) -> list[dict[str, Any]]:
        return [v for v in [*_json("volumes.json")["Volumes"], *self._created_volumes] if v["Name"] not in self._removed_volumes]

    # -- http --------------------------------------------------------------------------------------------------------

    @staticmethod
    def _head(status: int, headers: dict[str, str]) -> bytes:
        phrase = "UPGRADED" if status == 101 else http.HTTPStatus(status).phrase
        return (f"HTTP/1.1 {status} {phrase}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n").encode("latin-1")

    def _send(self, writer: asyncio.StreamWriter, status: int, body: Any = None) -> None:
        if body is None:
            writer.write(self._head(status, {"Content-Length": "0", "Connection": "close"}) if status != 204 else self._head(status, {"Connection": "close"}))
            return
        payload = _compact(body)
        if self.compose_root:
            root = self.compose_root
            # only the compose files named by the labels move; every other /srv path stays as the fixtures have it
            text = re.sub(
                r'("com\.docker\.compose\.project\.config_files":")([^"]*)(")',
                lambda m: m.group(1) + (self.config_files_label if self.config_files_label is not None else m.group(2).replace("/srv/", f"{root}/")) + m.group(3),
                payload.decode("utf-8"),
            )
            payload = text.encode("utf-8")
        writer.write(self._head(status, {"Content-Type": "application/json", "Content-Length": str(len(payload)), "Connection": "close"}) + payload)

    def _fail(self, writer: asyncio.StreamWriter, status: int, message: str) -> None:
        self._send(writer, status, {"message": message})

    @staticmethod
    def _start_chunked(writer: asyncio.StreamWriter, content_type: str) -> None:
        writer.write(FakeEngine._head(200, {"Content-Type": content_type, "Transfer-Encoding": "chunked", "Connection": "close"}))

    @staticmethod
    def _write_chunk(writer: asyncio.StreamWriter, data: bytes) -> None:
        if not data or writer.is_closing():
            return
        writer.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")

    @staticmethod
    def _end_chunked(writer: asyncio.StreamWriter) -> None:
        if not writer.is_closing():
            writer.write(b"0\r\n\r\n")

    async def _connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            lines = raw.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:] if ":" in line)}
            length = int(headers.get("content-length", "0") or 0)
            data = await reader.readexactly(length) if length else b""
            url = urlsplit(target)
            path = re.sub(r"^/v\d+\.\d+", "", url.path)
            query = dict(parse_qsl(url.query, keep_blank_values=True))
            body: Any = None
            if data:
                try:
                    body = json.loads(data)
                except ValueError:
                    body = None
            entry: dict[str, Any] = {"method": method, "path": path, "query": query}
            if body is not None and method in ("POST", "DELETE"):
                entry["body"] = body
            if headers.get("upgrade"):
                entry["query"] = {}
                self.requests.append(entry)
                await self._upgrade(path, reader, writer)
                return
            self.requests.append(entry)
            if self.hang is not None and self.hang.search(path):
                await asyncio.Event().wait()
            try:
                await self._route(method, path, query, body, writer)
            except Exception as err:  # noqa: BLE001
                self._fail(writer, 500, f"fake engine: {err}")
            await writer.drain()
            # a follower (logs --follow, events) keeps the connection open until the client goes away
            while (any(f[1] is writer for f in self._followers) or writer in self._event_followers) and not writer.is_closing():
                if reader.at_eof():
                    break
                await asyncio.sleep(0.02)
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self._writers.discard(writer)
            self._followers = [f for f in self._followers if f[1] is not writer]
            self._event_followers = [w for w in self._event_followers if w is not writer]
            writer.close()

    async def _route(self, method: str, path: str, query: dict[str, str], body: Any, writer: asyncio.StreamWriter) -> None:
        send, fail = (lambda status, payload=None: self._send(writer, status, payload)), (lambda status, text: self._fail(writer, status, text))
        if method == "GET" and path == "/version":
            return send(200, _json("version.json"))
        if method == "GET" and path == "/info":
            return send(200, _json("info.json"))
        if method == "GET" and path == "/system/df":
            return send(200, _json("df.json"))
        if method == "GET" and path == "/events":
            return self._events(query, writer)
        if method == "GET" and path == "/containers/json":
            listing = self._containers()
            if query.get("all") not in ("1", "true"):
                listing = [c for c in listing if c["State"] in ("running", "paused", "restarting")]
            if query.get("filters"):
                filters = json.loads(query["filters"])
                if filters.get("id"):
                    listing = [c for c in listing if any(c["Id"].startswith(i) for i in filters["id"])]
            return send(200, listing)
        m = re.match(r"^/containers/([^/]+)/json$", path)
        if m and method == "GET":
            c = self._find_container(unquote(m.group(1)))
            if not c:
                return fail(404, f"No such container: {m.group(1)}")
            return send(200, _json(f"container-{c['Names'][0][1:]}.json"))
        m = re.match(r"^/containers/([^/]+)/logs$", path)
        if m and method == "GET":
            return self._logs(unquote(m.group(1)), query, writer)
        m = re.match(r"^/containers/([^/]+)/stats$", path)
        if m and method == "GET":
            c = self._find_container(unquote(m.group(1)))
            if not c:
                return fail(404, f"No such container: {m.group(1)}")
            name = c["Names"][0][1:]
            file = f"stats-{'toolbox' if name.startswith('clone-') else name}.json"
            if not _exists(file):
                return fail(409, f"container {c['Id']} is not running")
            if self.stats_delay:
                self._stats_waiting += 1
                self.stats_peak = max(self.stats_peak, self._stats_waiting)
                await asyncio.sleep(self.stats_delay)
                self._stats_waiting -= 1
            samples = _json(file)
            n = self._stats_calls.get(name, 0)
            self._stats_calls[name] = n + 1
            return send(200, samples[n % len(samples)])
        m = re.match(r"^/containers/([^/]+)/(start|stop|restart|kill|pause|unpause)$", path)
        if m and method == "POST":
            return self._action(unquote(m.group(1)), m.group(2), writer)
        m = re.match(r"^/containers/([^/]+)/exec$", path)
        if m and method == "POST":
            c = self._find_container(unquote(m.group(1)))
            if not c:
                return fail(404, f"No such container: {m.group(1)}")
            if c["State"] == "paused":
                return fail(409, f"Container {c['Id']} is paused, unpause the container before exec")
            if c["State"] != "running":
                return fail(409, f"container {c['Id']} is not running")
            self._exec_count += 1
            exec_id = _sha(f"exec:{self._exec_count}")
            body = body or {}
            self._execs[exec_id] = {"container": c["Names"][0][1:], "cmd": body.get("Cmd") or [], "user": body.get("User"), "workdir": body.get("WorkingDir"), "tty": body.get("Tty") is True}
            return send(201, {"Id": exec_id})
        m = re.match(r"^/exec/([^/]+)/json$", path)
        if m and method == "GET":
            e = self._execs.get(m.group(1))
            if not e:
                return fail(404, f"No such exec instance: {m.group(1)}")
            polls = self._exec_polls.get(m.group(1), 0) + 1
            self._exec_polls[m.group(1)] = polls
            running = polls <= self.exec_running_polls
            code = None if running else (self._exec_fixture(e).get("exitCode") or 0)
            return send(200, {"ID": m.group(1), "Running": running, "ExitCode": code, "ContainerID": e["container"]})
        m = re.match(r"^/exec/([^/]+)/resize$", path)
        if m and method == "POST":
            self.resizes.append({"exec": m.group(1), "h": query.get("h", ""), "w": query.get("w", "")})
            return send(200)
        m = re.match(r"^/containers/([^/]+)$", path)
        if m and method == "DELETE":
            c = self._find_container(unquote(m.group(1)))
            if not c:
                return fail(404, f"No such container: {m.group(1)}")
            if c["State"] != "exited" and c["Id"] not in self._stopped_containers and query.get("force") != "1":
                return fail(409, f"You cannot remove a running container {c['Id']}. Stop the container before attempting removal or force remove")
            self._removed_containers.add(c["Id"])
            return send(204)
        # images
        if method == "GET" and path == "/images/json":
            return send(200, _json("images.json"))
        if method == "POST" and path == "/images/create":
            return await self._pull(query, writer)
        if method == "POST" and path == "/images/prune":
            return send(200, _json("images-prune.json"))
        m = re.match(r"^/images/(.+)$", path)
        if m and method == "DELETE":
            ref = unquote(m.group(1))
            image = next((i for i in _json("images.json") if i["Id"] == ref or i["Id"] == f"sha256:{ref}" or i["Id"].startswith(f"sha256:{ref}") or ref in (i.get("RepoTags") or [])), None)
            if not image:
                return fail(404, f"No such image: {ref}")
            user = next((c for c in self._containers() if c["ImageID"] == image["Id"]), None)
            if user and query.get("force") != "1":
                kind = "running" if user["State"] == "running" else "stopped"
                return fail(409, f"conflict: unable to delete {image['Id'][7:19]} (must be forced) - image is being used by {kind} container {user['Id'][:12]}")
            return send(200, _json("image-delete.json"))
        # volumes
        if method == "GET" and path == "/volumes":
            return send(200, {"Volumes": self._volumes(), "Warnings": None})
        if method == "POST" and path == "/volumes/prune":
            if self.old_volume_prune and query.get("filters") and json.loads(query["filters"]).get("all"):
                return fail(400, "invalid filter 'all'")
            return send(200, _json("volumes-prune.json"))
        if method == "POST" and path == "/volumes/create":
            body = body or {}
            volume = {
                "CreatedAt": "2026-12-04T10:15:00Z", "Driver": body.get("Driver") or "local", "Labels": body.get("Labels") or {},
                "Mountpoint": f"/var/lib/docker/volumes/{body.get('Name')}/_data", "Name": body.get("Name"), "Options": None, "Scope": "local",
            }
            if not any(v["Name"] == body.get("Name") for v in self._volumes()):
                self._created_volumes.append(volume)
            self._removed_volumes.discard(body.get("Name"))
            return send(201, volume)
        m = re.match(r"^/volumes/(.+)$", path)
        if m:
            name = unquote(m.group(1))
            volume = next((v for v in self._volumes() if v["Name"] == name), None)
            if not volume:
                return fail(404, f"get {name}: no such volume")
            if method == "GET":
                return send(200, volume)
            if method == "DELETE":
                users = [c for c in self._containers() if any(x.get("Name") == name for x in c.get("Mounts") or [])]
                if users:
                    return fail(409, f"remove {name}: volume is in use - [{', '.join(c['Id'] for c in users)}]")
                self._removed_volumes.add(name)
                return send(204)
        # networks
        if method == "GET" and path == "/networks":
            listing = self._networks()
            if query.get("filters"):
                labels = json.loads(query["filters"]).get("label") or []
                listing = [n for n in listing if all((n.get("Labels") or {}).get(label.split("=")[0]) == label.split("=")[1] for label in labels)]
            return send(200, listing)
        if method == "POST" and path == "/networks/prune":
            # the plugin removes the unused networks itself: the engine's prune would take those of hidden and protected containers
            return fail(500, "fake engine: the plugin must not call the engine's network prune")
        if method == "POST" and path == "/networks/create":
            body = body or {}
            if any(n["Name"] == body.get("Name") for n in self._networks()):
                return fail(409, f"network with name {body.get('Name')} already exists")
            network_id = _sha(f"network:{body.get('Name')}")
            self._created_networks.append({
                "Name": body.get("Name"), "Id": network_id, "Created": "2026-12-04T10:15:00.000000000Z", "Scope": "local",
                "Driver": body.get("Driver") or "bridge", "EnableIPv6": False,
                "IPAM": {"Driver": "default", "Options": None, "Config": (body.get("IPAM") or {}).get("Config") or []},
                "Internal": body.get("Internal") is True, "Attachable": False, "Ingress": False, "Containers": {}, "Options": {}, "Labels": {},
            })
            self._removed_networks.discard(body.get("Name"))
            return send(201, {"Id": network_id, "Warning": ""})
        m = re.match(r"^/networks/([^/]+)$", path)
        if m:
            ref = unquote(m.group(1))
            network = next((n for n in self._networks() if n["Name"] == ref or n["Id"] == ref or (len(ref) >= 3 and n["Id"].startswith(ref))), None)
            if not network:
                return fail(404, f"network {ref} not found")
            if method == "GET":
                return send(200, network)
            if method == "DELETE":
                if network["Name"] in ("bridge", "host", "none"):
                    return fail(403, f"{network['Name']} is a pre-defined network and cannot be removed")
                # only running containers have an endpoint on a network
                def live(cid: str) -> bool:
                    found = next((c for c in self._containers() if c["Id"] == cid), None)
                    return (found["State"] if found else "running") in ("running", "paused", "restarting")

                if any(cid not in self._removed_containers and live(cid) for cid in (network.get("Containers") or {})):
                    return fail(403, f"error while removing network: network {network['Name']} id {network['Id']} has active endpoints")
                self._removed_networks.add(network["Name"])
                return send(204)
        return fail(404, "page not found")

    def _events(self, query: dict[str, str], writer: asyncio.StreamWriter) -> None:
        since = float(query.get("since", 0))
        until = float(query["until"]) if "until" in query else None
        items = [e for e in _json("events.json") if e["time"] >= since and (until is None or e["time"] <= until)]
        self._start_chunked(writer, "application/json")
        self._write_chunk(writer, b"".join(_compact(e) + b"\n" for e in items))
        if until is not None:
            self._end_chunked(writer)
            return
        self._event_followers.append(writer)

    def _log_chunk(self, entries: list[dict[str, str]], timestamps: bool, tty: bool = False) -> bytes:
        def text(e: dict[str, str]) -> str:
            return f"{e['time'] + ' ' if timestamps else ''}{e['text']}\n"

        if tty:
            return "".join(text(e) for e in entries).encode()
        return b"".join(_frame(e["stream"], text(e)) for e in entries)

    def _logs(self, ref: str, query: dict[str, str], writer: asyncio.StreamWriter) -> None:
        c = self._find_container(ref)
        if not c:
            return self._fail(writer, 404, f"No such container: {ref}")
        name = c["Names"][0][1:]
        tty = _json(f"container-{name}.json")["Config"].get("Tty") is True
        entries = _json(f"logs-{name}.json")
        if name == "web" and self.long_log_line:
            entries = [*entries, {"stream": "stdout", "time": "2026-12-04T10:14:59.000000000Z", "text": "x" * self.long_log_line}]
        if query.get("since"):
            entries = [e for e in entries if _epoch(e["time"]) >= float(query["since"])]
        if query.get("tail") and query["tail"] != "all":
            entries = entries[-int(query["tail"]):] if int(query["tail"]) > 0 else []
        timestamps = query.get("timestamps") in ("1", "true")
        self._start_chunked(writer, "application/vnd.docker.raw-stream" if tty else "application/vnd.docker.multiplexed-stream")
        self._write_chunk(writer, self._log_chunk(entries, timestamps, tty))
        if query.get("follow") in ("1", "true"):
            self._followers.append((name, writer))
            return
        self._end_chunked(writer)

    def _action(self, ref: str, action: str, writer: asyncio.StreamWriter) -> None:
        c = self._find_container(ref)
        if not c:
            return self._fail(writer, 404, f"No such container: {ref}")
        state = c["State"]
        name = c["Names"][0][1:]
        if action == "start":
            self._stopped_containers.discard(c["Id"])
            if state == "running":
                return self._send(writer, 304)
            return self._fail(writer, 409, f"Container {c['Id']} is paused") if state == "paused" else self._send(writer, 204)
        if action == "stop":
            self._stopped_containers.add(c["Id"])
            return self._send(writer, 304) if state == "exited" else self._send(writer, 204)
        if action == "restart":
            return self._send(writer, 204)
        if action == "kill":
            if state in ("running", "paused"):
                return self._send(writer, 204)
            return self._fail(writer, 409, f"Cannot kill container: {name}: Container {c['Id']} is not running")
        if action == "pause":
            if state == "paused":
                return self._fail(writer, 409, f"Container {c['Id']} is already paused")
            return self._send(writer, 204) if state == "running" else self._fail(writer, 409, f"Container {c['Id']} is not running")
        if action == "unpause":
            return self._send(writer, 204) if state == "paused" else self._fail(writer, 409, f"Container {c['Id']} is not paused")

    async def _pull(self, query: dict[str, str], writer: asyncio.StreamWriter) -> None:
        repo = re.sub(r"@.*$", "", query.get("fromImage", ""))
        file = f"pull-{repo.replace('/', '_')}.json"
        if not _exists(file):
            return self._fail(writer, 404, f"pull access denied for {repo}, repository does not exist or may require 'docker login'")
        lines = _json(file)
        self._start_chunked(writer, "application/json")
        self._write_chunk(writer, ("\r\n".join(json.dumps(line, separators=(",", ":")) for line in lines[:4]) + "\r\n").encode())
        await writer.drain()
        if self.pull_drops:
            await asyncio.sleep(0.03)  # the first lines are out
            writer.transport.abort()
            return
        if self.pull_silent:
            await asyncio.Event().wait()
        assert self._pull_gate is not None
        await self._pull_gate.wait()
        self._write_chunk(writer, ("\r\n".join(json.dumps(line, separators=(",", ":")) for line in lines[4:]) + "\r\n").encode())
        self._end_chunked(writer)

    @staticmethod
    def _exec_fixture(e: dict[str, Any]) -> Any:
        fixtures = _json("exec.json")
        return fixtures["commands"].get(" ".join(e["cmd"])) or fixtures["default"]

    async def _upgrade(self, path: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        m = re.match(r"^/exec/([^/]+)/start$", path)
        e = self._execs.get(m.group(1)) if m else None
        if not m or not e:
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Type: application/json\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        if self.hang is not None and self.hang.search(path):
            await asyncio.Event().wait()
        try:
            if self.exec_start_delay:
                await asyncio.sleep(self.exec_start_delay)
            if writer.is_closing() or reader.at_eof():
                return
            await self._upgraded(e, reader, writer)
        finally:
            self.exec_sockets_closed += 1
            writer.close()

    async def _upgraded(self, e: dict[str, Any], reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(self._head(101, {"Content-Type": "application/vnd.docker.raw-stream", "Connection": "Upgrade", "Upgrade": "tcp"}))
        fixture = self._exec_fixture(e)
        if not e["tty"]:
            if fixture.get("hang"):
                await asyncio.Event().wait()
            if fixture.get("bigOutput"):
                chunk = "y\n" * (512 * 1024)
                writer.write(_frame("stdout", chunk))
                writer.write(_frame("stdout", chunk))
                writer.write(_frame("stderr", "z\n"))
            for f in fixture.get("frames") or []:
                writer.write(_frame(f["stream"], f["text"]))
            await writer.drain()
            writer.close()
            return
        # interactive: a greeting, then every input echoed back, until the exit input
        script = _json("exec.json")["interactive"]
        writer.write(script["greeting"].encode())
        await writer.drain()
        while True:
            data = await reader.read(65536)
            if not data:
                break
            text = data.decode("utf-8")
            self.stdin.append(text)
            if text == script["exitOn"]:
                writer.write(script["exitMessage"].encode())
                await writer.drain()
                writer.close()
                return
            writer.write(f"{script['echoPrefix']}{text}".encode())
            await writer.drain()
        writer.close()

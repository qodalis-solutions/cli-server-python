"""Registry logins (section 14.1): the normalized server names, the limits, the store in the plugin's data folder
(``registries.json``, 0600, written through a temporary file and a rename) and the two ways a login reaches the engine
or the compose CLI (the ``X-Registry-Auth`` header of a pull, the ``config.json`` of ``DOCKER_CONFIG``).  The password
lives only in the store, in those two places and in the memory of the request that checks it: it is never answered,
logged, audited or put in an error text."""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional, TypeVar

from .engine import DockerError

MAX_REGISTRIES = 50
DOCKER_HUB = "docker.io"
#: The server name Docker Hub has in the ``config.json`` of the docker CLI.
DOCKER_HUB_CONFIG_KEY = "https://index.docker.io/v1/"
_HUB_ALIASES = {"docker.io", "index.docker.io", "registry-1.docker.io"}
_CONTROL = re.compile(r"[\u0000-\u001f\u007f]")
_HOST = re.compile(r"[a-z0-9]([a-z0-9._-]*[a-z0-9])?(:[0-9]{1,5})?")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://")
_STALE_TEMP = re.compile(r"^registries\.json\.[0-9a-f]+\.tmp$")

T = TypeVar("T")


@dataclass
class RegistryEntry:
    """A login as it is kept."""

    server: str
    username: str
    password: str = field(repr=False)
    added_by: str
    added_at: str
    updated_at: str

    def stored(self) -> dict[str, str]:
        """The entry as the file keeps it."""
        return {"server": self.server, "username": self.username, "password": self.password, "addedBy": self.added_by, "addedAt": self.added_at, "updatedAt": self.updated_at}


def to_registry(entry: RegistryEntry) -> dict[str, str]:
    """What the routes answer: the entry without its password."""
    return {"server": entry.server, "username": entry.username, "addedBy": entry.added_by, "addedAt": entry.added_at, "updatedAt": entry.updated_at}


def normalize_registry_server(value: Any) -> str:
    """The server of a registry as it is kept: lower case, no scheme, no path, no trailing ``/``; Docker Hub is ``docker.io``
    (``index.docker.io``, ``registry-1.docker.io`` and ``https://index.docker.io/v1/`` mean the same).  400 for text that is
    not a host name with an optional port."""
    if not isinstance(value, str) or len(value) < 1 or len(value) > 253:
        raise DockerError(400, "server must be 1 to 253 characters")
    if _CONTROL.search(value):
        raise DockerError(400, "server must not contain control characters")
    text = _SCHEME.sub("", value.lower(), count=1)
    slash = text.find("/")
    if slash >= 0:
        text = text[:slash]
    if not _HOST.fullmatch(text):
        raise DockerError(400, "server must be a registry host name, for example ghcr.io")
    return DOCKER_HUB if text in _HUB_ALIASES else text


def registry_of_image(image_name: str) -> str:
    """The registry an image comes from, by Docker's ``splitDockerDomain``: the part before the first ``/`` is a registry host when it
    contains a ``.`` or ``:``, is ``localhost`` or contains an upper-case letter (then matched lower-cased); anything else is Docker Hub."""
    slash = image_name.find("/")
    if slash < 0:
        return DOCKER_HUB
    first = image_name[:slash]
    if "." in first or ":" in first or first == "localhost" or first != first.lower():
        return DOCKER_HUB if first.lower() in _HUB_ALIASES else first.lower()
    return DOCKER_HUB


def check_username(value: Any) -> str:
    if not isinstance(value, str) or len(value) < 1 or len(value) > 255:
        raise DockerError(400, "username must be 1 to 255 characters")
    if _CONTROL.search(value):
        raise DockerError(400, "username must not contain control characters")
    # the username and the password are joined with a colon in the config.json of compose
    if ":" in value:
        raise DockerError(400, "username must not contain ':'")
    return value


def check_password(value: Any) -> str:
    if not isinstance(value, str) or len(value) < 1 or len(value) > 4096:
        raise DockerError(400, "password must be 1 to 4096 characters")
    if _CONTROL.search(value):
        raise DockerError(400, "password must not contain control characters")
    return value


def scrub(text: str, *secret_values: Optional[str]) -> str:
    """``text`` with every occurrence of the passwords replaced by ``***`` (an engine's message is never trusted not to echo one)."""
    result = text
    for secret in secret_values:
        if secret:
            result = result.replace(secret, "***")
    return result


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def registry_auth_header(entry: RegistryEntry) -> str:
    """The ``X-Registry-Auth`` header of a pull: base64url of the JSON ``{ username, password, serveraddress }``."""
    payload = json.dumps({"username": entry.username, "password": entry.password, "serveraddress": entry.server}, separators=(",", ":"), ensure_ascii=False)
    return _b64url(payload.encode("utf-8"))


def docker_config_json(entries: list[RegistryEntry]) -> str:
    """The ``config.json`` of the ``DOCKER_CONFIG`` folder of a compose run (Docker Hub as ``https://index.docker.io/v1/``; no credential helper)."""
    auths: dict[str, dict[str, str]] = {}
    for e in sorted(entries, key=lambda x: x.server):
        auths[DOCKER_HUB_CONFIG_KEY if e.server == DOCKER_HUB else e.server] = {"auth": _b64(f"{e.username}:{e.password}".encode("utf-8"))}
    return json.dumps({"auths": auths}, separators=(",", ":"), ensure_ascii=False)


def registry_secrets(entries: list[RegistryEntry]) -> list[str]:
    """Every form of the stored passwords a compose line could echo: clear, base64 of the password and of ``user:password`` (standard and URL-safe)."""
    out: list[str] = []
    for e in entries:
        for text in (e.password, f"{e.username}:{e.password}"):
            data = text.encode("utf-8")
            for form in (text, _b64(data), _b64url(data)):
                if form and form not in out:
                    out.append(form)
    return out


class RegistryStore:
    """The logins, in ``<plugin data dir>/registries.json`` (without a data folder, in memory only).  Every change is one
    read-modify-write run one after the other, written through a temporary file and a rename."""

    def __init__(self, data_dir: Optional[str] = None) -> None:
        self._data_dir = data_dir
        self._memory: list[RegistryEntry] = []
        self._lock = threading.Lock()
        self._remove_stale_temps()

    def _remove_stale_temps(self) -> None:
        """Temporary files of a write that never finished (``registries.json.<hex>.tmp``) older than an hour are removed."""
        if not self._data_dir:
            return
        try:
            for name in os.listdir(self._data_dir):
                if not _STALE_TEMP.match(name):
                    continue
                path = os.path.join(self._data_dir, name)
                if (time.time() - os.stat(path).st_mtime) * 1000 > 3_600_000:
                    os.remove(path)
        except OSError:
            pass  # no folder yet, or not readable: nothing to clean

    @property
    def _file(self) -> Optional[str]:
        return os.path.join(self._data_dir, "registries.json") if self._data_dir else None

    def load(self) -> list[RegistryEntry]:
        """The entries as the file has them; a file that cannot be read or parsed is a 500 (the credentials are never dropped silently)."""
        file = self._file
        if not file:
            return [replace(e) for e in self._memory]
        try:
            with open(file, encoding="utf-8") as handle:
                text = handle.read()
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            raise DockerError(500, "cannot read the registries file") from None
        try:
            parsed = json.loads(text)
            if not isinstance(parsed, dict) or not isinstance(parsed.get("registries"), list):
                raise ValueError("shape")
            entries: list[RegistryEntry] = []
            for raw in parsed["registries"]:
                if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) for k in ("server", "username", "password")):
                    raise ValueError("entry")
                entries.append(RegistryEntry(
                    raw["server"], raw["username"], raw["password"],
                    *("" if raw.get(k) is None else str(raw.get(k)) for k in ("addedBy", "addedAt", "updatedAt")),
                ))
            # a file somebody made readable again is tightened
            try:
                if os.stat(file).st_mode & 0o777 != 0o600:
                    os.chmod(file, 0o600)
            except OSError:
                pass  # the file is read anyway
            return sorted(entries, key=lambda e: e.server)
        except ValueError:
            raise DockerError(500, "cannot read the registries file") from None

    def find(self, server: str) -> Optional[RegistryEntry]:
        """The entry of a server, or None."""
        return next((e for e in self.load() if e.server == server), None)

    def _write(self, entries: list[RegistryEntry]) -> None:
        file = self._file
        ordered = sorted(entries, key=lambda e: e.server)
        if not file:
            self._memory = [replace(e) for e in ordered]
            return
        os.makedirs(self._data_dir or "", mode=0o700, exist_ok=True)
        temp = f"{file}.{secrets.token_hex(6)}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            try:
                data = memoryview((json.dumps({"registries": [e.stored() for e in ordered]}, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
                while data:
                    data = data[os.write(fd, data):]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.chmod(temp, 0o600)
            os.replace(temp, file)
        except BaseException:
            try:
                os.remove(temp)
            except OSError:
                pass
            raise

    def mutate(self, change: Callable[[list[RegistryEntry]], tuple[Optional[list[RegistryEntry]], T]]) -> T:
        """Runs a change after the ones before it: ``change`` gets the current entries and returns the ones to keep (or None for no write) and its result."""
        with self._lock:
            entries, result = change(self.load())
            if entries is not None:
                self._write(entries)
            return result

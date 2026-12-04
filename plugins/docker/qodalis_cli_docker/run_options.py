"""The options of ``docker run``, ``docker create`` and ``docker update`` (section 13), read from the raw command line as the Docker
CLI spells them.  Pure: it turns words into a (not yet validated) ContainerSpec dict; the service validates it.  The rules are
those of the Node plugin (``plugins/docker/run-options.ts``)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, NoReturn, Optional

from .containers import clean, js_round
from .engine import DockerError


def bad(text: str) -> NoReturn:
    raise DockerError(400, text)


_SIZE = re.compile(r"(\d+(?:\.\d+)?)([bkmg]?)b?", re.IGNORECASE)
_DURATION = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h)")
_DECIMAL = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?")


def parse_size(text: str, allow_unlimited: bool = False) -> int:
    """``512m``, ``1g``, ``100k``, ``2048`` -> bytes (1024-based, units b k m g); ``-1`` is allowed where the caller says so."""
    if allow_unlimited and text == "-1":
        return -1
    m = _SIZE.fullmatch(text.strip())
    if not m:
        bad(f"invalid size {text} (use b, k, m or g, for example 512m)")
    return js_round(float(m.group(1)) * {"": 1, "b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[m.group(2).lower()])


def parse_duration(text: str) -> float | int:
    """``500ms``, ``30s``, ``5m``, ``1h`` and Go's compound form (``1m30s``, ``1h2m``) -> seconds."""
    value = text.strip()
    if value == "0":
        return 0
    units = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
    total = 0.0
    at = 0
    while at < len(value):
        m = _DURATION.match(value, at)
        if not m:
            bad(f"invalid duration {text} (use ms, s, m or h, for example 30s or 1m30s)")
        total += float(m.group(1)) * units[m.group(2)]
        at = m.end()
    if not value:
        bad(f"invalid duration {text} (use ms, s, m or h, for example 30s or 1m30s)")
    return clean(total)


def _count(text: str, name: str) -> int:
    return int(text.strip()) if re.fullmatch(r"-?\d+", text.strip()) else bad(f"{name} must be a whole number")


def _decimal(text: str, name: str) -> float | int:
    return clean(float(text.strip())) if _DECIMAL.fullmatch(text.strip()) else bad(f"{name} must be a number")


def parse_publish(text: str) -> dict[str, Any]:
    """``[ip:][public:]private[/proto]``, the ip of IPv6 in brackets."""
    rest = text
    ptype: Optional[str] = None
    slash = rest.rfind("/")
    if slash >= 0:
        ptype = rest[slash + 1:]
        rest = rest[:slash]
    ip: Optional[str] = None
    if rest.startswith("["):
        end = rest.find("]")
        if end < 0 or rest[end + 1:end + 2] != ":":
            bad(f"invalid publish {text}")
        ip = rest[1:end]
        rest = rest[end + 2:]
    parts = rest.split(":")
    if len(parts) > 3 or (ip is not None and len(parts) > 2) or (ip is None and len(parts) == 3 and not parts[0]):
        bad(f"invalid publish {text}")
    if ip is None and len(parts) == 3:
        ip = parts.pop(0)

    def port(s: str) -> int:
        return int(s) if re.fullmatch(r"\d+", s) else bad(f"invalid publish {text}")

    out: dict[str, Any] = {"private": port(parts[-1])}
    if len(parts) == 2 and parts[0] != "":
        out["public"] = port(parts[0])
    if ip:
        out["ip"] = ip
    if ptype:
        out["type"] = ptype
    return out


def parse_volume(text: str) -> dict[str, Any]:
    """``source:destination[:ro]`` (a source starting with ``/`` is a bind, else a volume name) or just ``destination`` (anonymous volume)."""
    parts = text.split(":")
    if len(parts) > 3:
        bad(f"invalid volume {text}")
    if len(parts) == 1:
        return {"type": "volume", "destination": parts[0]}
    source, destination = parts[0], parts[1]
    options = parts[2] if len(parts) > 2 else None
    if not source:
        bad(f"invalid volume {text}")
    mount: dict[str, Any] = {"type": "bind" if source.startswith("/") else "volume", "source": source, "destination": destination}
    for o in options.split(",") if options else []:
        if o == "ro":
            mount["readOnly"] = True
        elif o != "rw":
            bad(f"unknown volume option {o}")
    return mount


def parse_mount(text: str) -> dict[str, Any]:
    """``type=bind,source=/a,target=/b,readonly``"""
    mount: dict[str, Any] = {"type": "volume"}
    for part in text.split(","):
        eq = part.find("=")
        key = part if eq < 0 else part[:eq]
        value = None if eq < 0 else part[eq + 1:]
        if key == "type":
            mount["type"] = value
        elif key in ("source", "src"):
            mount["source"] = value
        elif key in ("target", "destination", "dst"):
            mount["destination"] = value
        elif key in ("readonly", "ro"):
            mount["readOnly"] = value is None or value == "true" or value == "1"
        elif key == "tmpfs-size":
            mount["tmpfsSizeBytes"] = parse_size(value if value is not None else "")
        else:
            bad(f"unknown mount option {key}")
    return mount


def parse_restart(text: str) -> dict[str, Any]:
    """``restart`` value: ``no``, ``always``, ``unless-stopped``, ``on-failure[:n]``."""
    parts = text.split(":")
    name = parts[0]
    retries = parts[1] if len(parts) > 1 else None
    extra = parts[2] if len(parts) > 2 else None
    if name not in ("no", "always", "unless-stopped", "on-failure") or extra is not None:
        bad(f"invalid restart policy {text}")
    if retries is not None and name != "on-failure":
        bad("a retry count only applies to the on-failure restart policy")
    out: dict[str, Any] = {"restartPolicy": name}
    if retries is not None:
        out["maxRetries"] = _count(retries, "the restart retry count")
    return out


def _key_value(text: str, what: str) -> tuple[str, str]:
    eq = text.find("=")
    if eq < 0:
        return text, ""
    if eq == 0:
        bad(f"invalid {what} {text}")
    return text[:eq], text[eq + 1:]


@dataclass
class _State:
    spec: dict[str, Any] = field(default_factory=dict)
    networks: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    ipv4: Optional[str] = None
    ipv6: Optional[str] = None
    health: dict[str, Any] = field(default_factory=dict)
    pull: Optional[str] = None
    host: Optional[str] = None
    positionals: list[str] = field(default_factory=list)


@dataclass
class _Option:
    name: str
    kind: str  # "bool" | "value"
    apply: Callable[[_State, str], None]
    short: Optional[str] = None
    #: Only ``docker run`` and ``docker create`` have it (the options of ``docker update`` are a few).
    run: bool = False


def _push(s: _State, key: str, value: Any) -> None:
    s.spec.setdefault(key, []).append(value)


def _set(key: str, f: Callable[[str], Any] = lambda v: v) -> Callable[[_State, str], None]:
    def apply(s: _State, v: str) -> None:
        s.spec[key] = f(v)

    return apply


def _flag(key: str) -> Callable[[_State, str], None]:
    def apply(s: _State, v: str) -> None:
        s.spec[key] = True

    return apply


def _add(key: str, f: Callable[[str], Any] = lambda v: v) -> Callable[[_State, str], None]:
    def apply(s: _State, v: str) -> None:
        _push(s, key, f(v))

    return apply


def _map_entry(key: str, what: str) -> Callable[[_State, str], None]:
    def apply(s: _State, v: str) -> None:
        k, value = _key_value(v, what)
        s.spec.setdefault(key, {})[k] = value

    return apply


def _env_file(s: _State, v: str) -> None:
    bad("--env-file is not supported")


def _tmpfs(s: _State, v: str) -> None:
    colon = v.find(":")
    mount: dict[str, Any] = {"type": "tmpfs", "destination": v if colon < 0 else v[:colon]}
    for o in [] if colon < 0 else v[colon + 1:].split(","):
        key, value = _key_value(o, "tmpfs option")
        if key != "size":
            bad(f"unknown tmpfs option {key}")
        mount["tmpfsSizeBytes"] = parse_size(value)
    _push(s, "mounts", mount)


def _ulimit(s: _State, v: str) -> None:
    name, limit = _key_value(v, "ulimit")
    pieces = limit.split(":")
    soft = pieces[0]
    hard = pieces[1] if len(pieces) > 1 else soft
    _push(s, "ulimits", {"name": name, "soft": _count(soft, "--ulimit"), "hard": _count(hard, "--ulimit")})


def _device(s: _State, v: str) -> None:
    pieces = v.split(":")
    host = pieces[0]
    container = pieces[1] if len(pieces) > 1 else None
    permissions = pieces[2] if len(pieces) > 2 else None
    extra = pieces[3] if len(pieces) > 3 else None
    if not host or extra is not None:
        bad(f"invalid device {v}")
    device: dict[str, Any] = {"host": host}
    if container:
        device["container"] = container
    if permissions:
        device["permissions"] = permissions
    _push(s, "devices", device)


def _pull(s: _State, v: str) -> None:
    if v not in ("missing", "always", "never"):
        bad("--pull must be missing, always or never")
    s.pull = v


def _health(key: str, f: Callable[[str], Any]) -> Callable[[_State, str], None]:
    def apply(s: _State, v: str) -> None:
        s.health[key] = f(v)

    return apply


def _restart(s: _State, v: str) -> None:
    s.spec.update(parse_restart(v))


def _host(s: _State, v: str) -> None:
    s.host = v


def _no_healthcheck(s: _State, v: str) -> None:
    s.health["none"] = True


def _net(attr: str) -> Callable[[_State, str], None]:
    def apply(s: _State, v: str) -> None:
        if attr == "networks":
            s.networks.append(v)
        elif attr == "aliases":
            s.aliases.append(v)
        else:
            setattr(s, attr, v)

    return apply


def _noop(s: _State, v: str) -> None:
    return None


def _o(name: str, kind: str, apply: Callable[[_State, str], None], short: Optional[str] = None, run: bool = False) -> _Option:
    return _Option(name, kind, apply, short, run)


OPTIONS: list[_Option] = [
    _o("host", "value", _host),
    _o("name", "value", _set("name"), run=True),
    _o("publish", "value", _add("ports", parse_publish), "p", True),
    _o("publish-all", "bool", _flag("publishAll"), "P", True),
    _o("env", "value", _add("env"), "e", True),
    _o("env-file", "value", _env_file, run=True),
    _o("label", "value", _map_entry("labels", "label"), "l", True),
    _o("volume", "value", _add("mounts", parse_volume), "v", True),
    _o("mount", "value", _add("mounts", parse_mount), run=True),
    _o("tmpfs", "value", _tmpfs, run=True),
    _o("network", "value", _net("networks"), run=True),
    _o("network-alias", "value", _net("aliases"), run=True),
    _o("ip", "value", _net("ipv4"), run=True),
    _o("ip6", "value", _net("ipv6"), run=True),
    _o("dns", "value", _add("dns"), run=True),
    _o("dns-search", "value", _add("dnsSearch"), run=True),
    _o("dns-option", "value", _add("dnsOptions"), run=True),
    _o("add-host", "value", _add("extraHosts"), run=True),
    _o("restart", "value", _restart),
    _o("memory", "value", _set("memoryBytes", lambda v: parse_size(v)), "m"),
    _o("memory-reservation", "value", _set("memoryReservationBytes", lambda v: parse_size(v))),
    _o("memory-swap", "value", _set("memorySwapBytes", lambda v: parse_size(v, True))),
    _o("cpus", "value", _set("cpus", lambda v: _decimal(v, "--cpus"))),
    _o("cpu-shares", "value", _set("cpuShares", lambda v: _count(v, "--cpu-shares"))),
    _o("cpuset-cpus", "value", _set("cpusetCpus")),
    _o("pids-limit", "value", _set("pidsLimit", lambda v: _count(v, "--pids-limit"))),
    _o("shm-size", "value", _set("shmSizeBytes", lambda v: parse_size(v)), run=True),
    _o("ulimit", "value", _ulimit, run=True),
    _o("health-cmd", "value", _health("cmd", lambda v: v), run=True),
    _o("health-interval", "value", _health("interval", parse_duration), run=True),
    _o("health-timeout", "value", _health("timeout", parse_duration), run=True),
    _o("health-start-period", "value", _health("startPeriod", parse_duration), run=True),
    _o("health-retries", "value", _health("retries", lambda v: _count(v, "--health-retries")), run=True),
    _o("no-healthcheck", "bool", _no_healthcheck, run=True),
    _o("stop-signal", "value", _set("stopSignal"), run=True),
    _o("stop-timeout", "value", _set("stopTimeoutSeconds", lambda v: _count(v, "--stop-timeout")), run=True),
    _o("init", "bool", _flag("init"), run=True),
    _o("read-only", "bool", _flag("readOnlyRootfs"), run=True),
    _o("rm", "bool", _flag("autoRemove"), run=True),
    _o("log-driver", "value", _set("logDriver"), run=True),
    _o("log-opt", "value", _map_entry("logOptions", "log option"), run=True),
    _o("sysctl", "value", _map_entry("sysctls", "sysctl"), run=True),
    _o("cap-add", "value", _add("capAdd"), run=True),
    _o("cap-drop", "value", _add("capDrop"), run=True),
    _o("privileged", "bool", _flag("privileged"), run=True),
    _o("device", "value", _device, run=True),
    _o("security-opt", "value", _add("securityOpt"), run=True),
    _o("pid", "value", _set("pidMode"), run=True),
    _o("ipc", "value", _set("ipcMode"), run=True),
    _o("userns", "value", _set("usernsMode"), run=True),
    _o("cgroupns", "value", _set("cgroupnsMode"), run=True),
    _o("platform", "value", _set("platform"), run=True),
    _o("workdir", "value", _set("workdir"), "w", True),
    _o("user", "value", _set("user"), "u", True),
    _o("hostname", "value", _set("hostname"), "h", True),
    _o("domainname", "value", _set("domainname"), run=True),
    _o("entrypoint", "value", _set("entrypoint", lambda v: [v]), run=True),
    _o("tty", "bool", _flag("tty"), "t", True),
    _o("interactive", "bool", _flag("openStdin"), "i", True),
    _o("detach", "bool", _noop, "d", True),
    _o("pull", "value", _pull, run=True),
]

#: The long names of the options of ``docker run`` and ``docker create`` (for the command's parameter list).
RUN_OPTION_NAMES: list[dict[str, Any]] = [
    {"name": o.name, "short": o.short, "kind": o.kind} for o in OPTIONS if o.run or o.name in ("host", "restart", "memory")
]

_BY_LONG = {o.name: o for o in OPTIONS}
_BY_SHORT = {o.short: o for o in OPTIONS if o.short}


@dataclass
class ParsedLine:
    spec: dict[str, Any]
    #: Words that are not options: for ``run`` and ``create`` the image and the command; for ``update`` the containers.
    positionals: list[str]
    #: Whether any option was given.
    options: int
    host: Optional[str] = None
    pull: Optional[str] = None


def parse_options(words: list[str], mode: str) -> ParsedLine:
    """Reads the words after the sub-command.  ``run`` and ``create`` stop reading options at the first word that is not one (the
    image: everything after it is the command, as in Docker); ``update`` reads options anywhere and returns the other words."""
    s = _State()
    options = 0

    def usable(o: Optional[_Option], typed: str) -> _Option:
        if o is None or (mode == "update" and o.run):
            bad(f"unknown option {typed}")
        return o

    i = 0
    while i < len(words):
        w = words[i]
        if w == "--":
            i += 1
            break
        if w.startswith("--"):
            eq = w.find("=")
            typed = w if eq < 0 else w[:eq]
            definition = usable(_BY_LONG.get(typed[2:]), typed)
            if definition.kind == "bool":
                given = "true" if eq < 0 else w[eq + 1:]
                if given == "false":
                    i += 1
                    continue
                if given != "true":
                    bad(f"option {typed} takes no value")
                value = ""
            elif eq >= 0:
                value = w[eq + 1:]
            else:
                if i + 1 >= len(words):
                    bad(f"option {typed} needs a value")
                i += 1
                value = words[i]
            definition.apply(s, value)
            options += 1
            i += 1
            continue
        if w.startswith("-") and len(w) > 1:
            for k in range(1, len(w)):
                typed = f"-{w[k]}"
                definition = usable(_BY_SHORT.get(w[k]), typed)
                if definition.kind == "bool":
                    definition.apply(s, "")
                    options += 1
                    continue
                value = w[k + 1:]
                if value.startswith("="):
                    value = value[1:]
                if not value:
                    if i + 1 >= len(words):
                        bad(f"option {typed} needs a value")
                    i += 1
                    value = words[i]
                definition.apply(s, value)
                options += 1
                break
            i += 1
            continue
        if mode == "run":
            break  # the image
        s.positionals.append(w)
        i += 1
    rest = words[i:]
    positionals = rest if mode == "run" else [*s.positionals, *rest]
    spec = s.spec

    # networks: the first one is the mode or the first network
    if s.networks:
        first = s.networks[0]
        if first in ("host", "none") or first.startswith("container:"):
            spec["networkMode"] = first
            if len(s.networks) > 1:
                spec["networks"] = [{"name": name} for name in s.networks[1:]]  # refused by the spec check
        elif len(s.networks) == 1 and first in ("bridge", "default"):
            spec["networkMode"] = first
        else:
            spec["networks"] = [{"name": name} for name in s.networks]
    if s.aliases or s.ipv4 or s.ipv6:
        first_network = (spec.get("networks") or [None])[0]
        if not first_network:
            bad("--network-alias, --ip and --ip6 need a network (--network <name>)")
        if s.aliases:
            first_network["aliases"] = s.aliases
        if s.ipv4:
            first_network["ipv4Address"] = s.ipv4
        if s.ipv6:
            first_network["ipv6Address"] = s.ipv6
    # health check
    h = s.health
    given = [k for k in ("cmd", "interval", "timeout", "startPeriod", "retries") if k in h]
    if h.get("none"):
        if given:
            bad("--no-healthcheck cannot be combined with the other --health options")
        spec["healthcheck"] = {"test": ["NONE"]}
    elif given:
        if "cmd" not in h:
            bad("the --health options need --health-cmd")
        check: dict[str, Any] = {"test": ["CMD-SHELL", h["cmd"]]}
        if "interval" in h:
            check["intervalSeconds"] = h["interval"]
        if "timeout" in h:
            check["timeoutSeconds"] = h["timeout"]
        if "startPeriod" in h:
            check["startPeriodSeconds"] = h["startPeriod"]
        if "retries" in h:
            check["retries"] = h["retries"]
        spec["healthcheck"] = check
    return ParsedLine(spec=spec, positionals=positionals, options=options, host=s.host, pull=s.pull)


def words_after_verb(tokens: list[str], verb: str) -> dict[str, Any]:
    """The words after ``docker [--host x] <verb>`` of a raw command line, plus the host given before the verb.  Without the verb
    in the line the whole list is returned as it is.  Returns ``{"host": ..., "words": [...]}``."""
    host: Optional[str] = None
    i = 1
    while i < len(tokens):
        t = tokens[i]
        if t == verb:
            return {"host": host, "words": tokens[i + 1:]}
        m = re.fullmatch(r"--host(?:=(.*))?", t, re.DOTALL)
        if m:
            if m.group(1) is not None:
                host = m.group(1)
            else:
                host = tokens[i + 1] if i + 1 < len(tokens) else None
                i += 1
        i += 1
    return {"host": host, "words": tokens[1:]}

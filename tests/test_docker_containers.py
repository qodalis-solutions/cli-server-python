"""Creating and editing containers (section 13 of the contract): the ContainerSpec rules, the settings (``bindMounts``,
``allowPrivileged``), the engine mapping, the spec read, create and edit (in place and by recreate, with the restore), the
refusals, the audit entries, permissions and the ``docker run`` / ``create`` / ``update`` commands (the Python port of
``docker-containers.test.ts``)."""

from __future__ import annotations

import re
from typing import Any, Callable, Iterator, Optional
from urllib.parse import unquote

import pytest

from qodalis_cli_docker import (
    DockerError, bind_allowed, canonical_spec, changed_fields, map_spec, mask_spec, normalize_host_path, parse_duration, parse_mount, parse_options,
    parse_publish, parse_restart, parse_size, parse_volume, resolve_masked, spec_from_inspect, validate_spec, words_after_verb,
)
from qodalis_cli_server_abstractions import split_shell_words

from .command_helpers import add_users, protect, run_command, sub_permissions
from .docker_helpers import DOCKER, start_docker, until

OLD_TOOLBOX = "bed3af926db9996933a56c0724f164c7e7328e1c6a3c43c4fd2b4008085a92b9"
ANON_VOLUME = "09dc7ce4181304e69bba51165964198bba43fdb169e4373652b888357db7eba7"


def matches(actual: Any, expected: Any) -> bool:
    """``toMatchObject``: every key of ``expected`` is in ``actual`` with a matching value (lists match element by element)."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and matches(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(matches(a, e) for a, e in zip(actual, expected))
    return bool(actual == expected)


def assert_matches(actual: Any, expected: Any) -> None:
    assert matches(actual, expected), f"{actual!r} does not match {expected!r}"


class Ctx:
    """A server on a fake engine, with the calls of the tests (the ``start()`` of the Node tests)."""

    def __init__(self, h: Any) -> None:
        self.h = h

    def get(self, path: str) -> Any:
        return self.h.client.get(f"{DOCKER}{path}")

    def post(self, path: str, body: Any = None) -> Any:
        return self.h.client.post(f"{DOCKER}{path}", json=body) if body is not None else self.h.client.post(f"{DOCKER}{path}")

    def put(self, path: str, body: Any = None) -> Any:
        return self.h.client.put(f"{DOCKER}{path}", json=body) if body is not None else self.h.client.put(f"{DOCKER}{path}")

    def wait(self, op_id: str) -> dict[str, Any]:
        """The operation once it ended."""
        until(lambda: self.get(f"/operations/{op_id}").json()["operation"]["state"] != "running")
        return self.get(f"/operations/{op_id}").json()["operation"]

    def create(self, spec: dict[str, Any], **extra: Any) -> dict[str, Any]:
        """Creates a container and waits for the operation."""
        res = self.post("/admin/containers", {"spec": spec, **extra})
        assert res.status_code == 202, res.text
        return self.wait(res.json()["operation"]["id"])

    def spec_of(self, ref: str) -> dict[str, Any]:
        """The spec of a container as the Console would load it."""
        res = self.get(f"/admin/containers/{ref}/spec")
        assert res.status_code == 200, res.text
        return res.json()["spec"]

    def edit(self, ref: str, change: Callable[[dict[str, Any]], dict[str, Any]], **extra: Any) -> dict[str, Any]:
        res = self.put(f"/admin/containers/{ref}", {"spec": change(self.spec_of(ref)), **extra})
        assert res.status_code == 202, res.text
        return self.wait(res.json()["operation"]["id"])

    def delete(self, path: str) -> Any:
        return self.h.client.delete(f"{DOCKER}{path}")

    def calls(self, method: str, prefix: str) -> list[dict[str, Any]]:
        return self.h.engine.calls(method, prefix)

    def changes(self, start: int = 0) -> list[str]:
        """The engine requests that change something (everything but reads), as ``METHOD path``."""
        return [
            f"{r['method']} {r['path']}{'?name=' + r['query']['name'] if r['query'].get('name') else ''}"
            for r in self.h.engine.requests[start:] if r["method"] != "GET"
        ]


@pytest.fixture()
def start() -> Iterator[Callable[..., Ctx]]:
    started: list[Any] = []

    def make(**options: Any) -> Ctx:
        # the fixture container ``toolbox`` has fields allowPrivileged gates, so its recreating edits need the setting: on unless a test says otherwise
        options["settings"] = {"allow_privileged": True, **(options.get("settings") or {})}
        h = start_docker(**options)
        started.append(h)
        return Ctx(h)

    yield make
    for h in reversed(started):
        h.close()


def with_(spec: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """``{...spec, ...changes}``: a change of ``None`` drops the key (``undefined``)."""
    out = dict(spec)
    for key, value in changes.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = value
    return out


# -- ContainerSpec validation -------------------------------------------------------------------------------------------


def bad(spec: Any, text: str) -> None:
    with pytest.raises(DockerError, match=re.escape(text)):
        validate_spec(spec)


def test_validation_needs_an_object_with_an_image_unknown_fields_are_400() -> None:
    bad(None, "spec must be an object")
    bad([], "spec must be an object")
    bad({}, "image is required")
    bad({"image": "a", "colour": "red"}, "unknown field colour")
    bad({"image": "a", "ports": [{"private": 80, "extra": 1}]}, "unknown field ports[0].extra")
    assert validate_spec({"image": "nginx"}) == {"image": "nginx"}


def test_validation_null_counts_as_missing() -> None:
    assert validate_spec({"image": "nginx", "name": None, "command": None, "memoryBytes": None}) == {"image": "nginx"}


def test_validation_image_1_to_255_characters_no_whitespace() -> None:
    bad({"image": ""}, "image must be an image name")
    bad({"image": "a b"}, "image must be an image name")
    bad({"image": "a" * 256}, "image must be an image name")
    bad({"image": 5}, "image must be an image name")
    assert len(validate_spec({"image": "a" * 255})["image"]) == 255


def test_validation_name_matches_the_pattern() -> None:
    for name in ["-x", "_x", "a b", "a/b", "", "a" * 129]:
        bad({"image": "a", "name": name}, "name must start with a letter or digit")
    for name in ["a", "A_b.c-1", "a" * 128]:
        assert validate_spec({"image": "a", "name": name})["name"] == name


def test_validation_command_and_entrypoint_are_string_arrays_workdir_is_absolute() -> None:
    bad({"image": "a", "command": "ls"}, "command must be an array of strings")
    bad({"image": "a", "command": [1]}, "command[0] must be a string")
    bad({"image": "a", "workdir": "work"}, "workdir must be an absolute path")
    assert validate_spec({"image": "a", "entrypoint": [""]})["entrypoint"] == [""]


def test_validation_user_hostname_domainname() -> None:
    for user in ["a b", ":x", "a:b:c"]:
        bad({"image": "a", "user": user}, "user must be user or user:group")
    for user in ["root", "1000:1000", "app:staff"]:
        assert validate_spec({"image": "a", "user": user})["user"] == user
    bad({"image": "a", "hostname": "-bad"}, "hostname must be a host name")
    bad({"image": "a", "domainname": "a b"}, "domainname must be a domain name")


def test_validation_env_is_name_equals_value_200_at_most() -> None:
    bad({"image": "a", "env": ["NOVALUE"]}, "env[0] must be NAME=value")
    bad({"image": "a", "env": ["=x"]}, "env[0] must be NAME=value")
    bad({"image": "a", "env": ["1BAD=x"]}, "env name 1BAD is invalid")
    bad({"image": "a", "env": [f"A{i}=1" for i in range(201)]}, "env has too many entries (200 at most)")
    assert validate_spec({"image": "a", "env": ["A=", "B=x=y"]})["env"] == ["A=", "B=x=y"]
    assert len(validate_spec({"image": "a", "env": [f"A{i}=1" for i in range(200)]})["env"]) == 200


def test_validation_labels_strings_100_at_most_compose_labels_are_reserved() -> None:
    bad({"image": "a", "labels": {"a": 1}}, "labels must be an object of strings")
    bad({"image": "a", "labels": {"com.docker.compose.project": "x"}}, "labels com.docker.compose.* are reserved")
    bad({"image": "a", "labels": {f"k{i}": "v" for i in range(101)}}, "labels has too many entries (100 at most)")
    assert validate_spec({"image": "a", "labels": {"com.docker.composer": "ok", "team": "x"}})["labels"] == {"com.docker.composer": "ok", "team": "x"}


def test_validation_ports() -> None:
    bad({"image": "a", "ports": [{}]}, "ports[0].private is required")
    bad({"image": "a", "ports": [{"private": 0}]}, "ports[0].private must be a whole number from 1 to 65535")
    bad({"image": "a", "ports": [{"private": 65536}]}, "ports[0].private must be a whole number from 1 to 65535")
    bad({"image": "a", "ports": [{"private": 80, "public": 65536}]}, "ports[0].public must be a whole number from 0 to 65535")
    bad({"image": "a", "ports": [{"private": 80, "ip": "localhost"}]}, "ports[0].ip must be an IP address")
    bad({"image": "a", "ports": [{"private": 80, "type": "icmp"}]}, "ports[0].type must be tcp, udp or sctp")
    bad({"image": "a", "ports": [{"private": i + 1} for i in range(101)]}, "ports has too many entries (100 at most)")
    port = {"private": 53, "public": 0, "ip": "::1", "type": "udp"}
    assert validate_spec({"image": "a", "ports": [port]})["ports"] == [port]


def test_validation_mounts() -> None:
    bad({"image": "a", "mounts": [{"type": "nfs", "destination": "/x"}]}, "mounts[0].type must be volume, bind or tmpfs")
    bad({"image": "a", "mounts": [{"type": "volume", "destination": "x"}]}, "mounts[0].destination must be an absolute path")
    bad({"image": "a", "mounts": [{"type": "bind", "destination": "/x"}]}, "mounts[0].source is required for a bind mount")
    bad({"image": "a", "mounts": [{"type": "bind", "source": "rel", "destination": "/x"}]}, "mounts[0].source must be an absolute path")
    bad({"image": "a", "mounts": [{"type": "tmpfs", "source": "x", "destination": "/x"}]}, "mounts[0]: tmpfs mounts take no source")
    bad({"image": "a", "mounts": [{"type": "volume", "source": "bad name", "destination": "/x"}]}, "mounts[0].source must be a volume name")
    bad({"image": "a", "mounts": [{"type": "volume", "destination": "/x", "tmpfsSizeBytes": 1}]}, "mounts[0].tmpfsSizeBytes only applies to tmpfs mounts")
    bad({"image": "a", "mounts": [{"type": "volume", "destination": "/x"}, {"type": "tmpfs", "destination": "/x"}]}, "more than one mount has destination /x")
    bad({"image": "a", "mounts": [{"type": "volume", "destination": f"/d{i}"} for i in range(51)]}, "mounts has too many entries (50 at most)")
    mounts = [{"type": "volume", "destination": "/anon"}, {"type": "tmpfs", "destination": "/t", "tmpfsSizeBytes": 5, "readOnly": True}]
    assert len(validate_spec({"image": "a", "mounts": mounts})["mounts"]) == 2


def test_validation_network_mode_and_networks() -> None:
    bad({"image": "a", "networkMode": "a b"}, "networkMode must be bridge")
    for mode in ["host", "none", "container:web"]:
        bad({"image": "a", "networkMode": mode, "networks": [{"name": "n"}]}, f"networks cannot be set with network mode {mode}")
    bad({"image": "a", "networkMode": "other", "networks": [{"name": "n"}]}, "networkMode other must be one of the networks")
    bad({"image": "a", "networks": [{"name": "n"}, {"name": "n"}]}, "network n is listed twice")
    bad({"image": "a", "networks": [{"name": "n", "ipv4Address": "::1"}]}, "networks[0].ipv4Address must be an IPv4 address")
    bad({"image": "a", "networks": [{"name": "n", "ipv6Address": "1.2.3.4"}]}, "networks[0].ipv6Address must be an IPv6 address")
    assert validate_spec({"image": "a", "networkMode": "container:web"})["networkMode"] == "container:web"
    assert len(validate_spec({"image": "a", "networkMode": "n", "networks": [{"name": "m"}, {"name": "n", "aliases": ["x"]}]})["networks"]) == 2


def test_validation_dns_and_extra_hosts() -> None:
    bad({"image": "a", "dns": ["dns.local"]}, "dns[0] must be an IP address")
    bad({"image": "a", "extraHosts": ["nocolon"]}, "extraHosts[0] must be host:ip")
    spec = {"image": "a", "dns": ["1.1.1.1"], "dnsSearch": ["a.b"], "dnsOptions": ["ndots:1"], "extraHosts": ["h:1.2.3.4", "g:host-gateway"]}
    assert len(validate_spec(spec)["extraHosts"]) == 2


def test_validation_restart_policy_and_max_retries() -> None:
    bad({"image": "a", "restartPolicy": "sometimes"}, "restartPolicy must be no, always, unless-stopped or on-failure")
    bad({"image": "a", "maxRetries": 3}, "maxRetries only applies to restartPolicy on-failure")
    bad({"image": "a", "restartPolicy": "always", "maxRetries": 3}, "maxRetries only applies to restartPolicy on-failure")
    bad({"image": "a", "restartPolicy": "on-failure", "maxRetries": 101}, "maxRetries must be a whole number from 0 to 100")
    assert validate_spec({"image": "a", "restartPolicy": "on-failure", "maxRetries": 100})["maxRetries"] == 100


def test_validation_resources() -> None:
    bad({"image": "a", "memoryBytes": 6291455}, "memory must be at least 6 MB")
    bad({"image": "a", "memoryBytes": 1.5}, "memoryBytes must be a whole number")
    bad({"image": "a", "memoryBytes": -1}, "memoryBytes must be a whole number")
    assert validate_spec({"image": "a", "memoryBytes": 0})["memoryBytes"] == 0
    assert validate_spec({"image": "a", "memoryBytes": 6291456})["memoryBytes"] == 6291456
    bad({"image": "a", "cpus": 0.001}, "cpus must be 0 (no limit) or a number from 0.01 to 1024")
    bad({"image": "a", "cpus": 1025}, "cpus must be 0 (no limit) or a number from 0.01 to 1024")
    for cpus in [0, 0.01, 1024]:
        assert validate_spec({"image": "a", "cpus": cpus})["cpus"] == cpus
    bad({"image": "a", "memorySwapBytes": -2}, "memorySwapBytes must be a whole number")
    spec = validate_spec({"image": "a", "memorySwapBytes": -1, "pidsLimit": -1, "memoryReservationBytes": 0, "cpuShares": 2, "shmSizeBytes": 1})
    assert_matches(spec, {"memorySwapBytes": -1, "pidsLimit": -1})
    bad({"image": "a", "cpusetCpus": "a"}, "cpusetCpus must be a list of CPUs")
    bad({"image": "a", "cpuShares": -1}, "cpuShares must be a whole number")
    assert validate_spec({"image": "a", "cpusetCpus": "0-2,5"})["cpusetCpus"] == "0-2,5"


def test_validation_ulimits_healthcheck_stop_signal_and_timeout() -> None:
    bad({"image": "a", "ulimits": [{"name": "NOFILE", "soft": 1, "hard": 2}]}, "ulimits[0].name must be a ulimit name")
    bad({"image": "a", "ulimits": [{"name": "nofile", "soft": 1}]}, "ulimits[0].hard must be a whole number")
    bad({"image": "a", "healthcheck": {"test": ["curl"]}}, "healthcheck.test must start with NONE, CMD or CMD-SHELL")
    bad({"image": "a", "healthcheck": {"test": ["CMD"]}}, "healthcheck.test CMD needs a command")
    bad({"image": "a", "healthcheck": {"test": ["CMD-SHELL", "a", "b"]}}, "healthcheck.test CMD-SHELL takes one command line")
    bad({"image": "a", "healthcheck": {"test": ["NONE", "x"]}}, "healthcheck.test NONE takes no arguments")
    bad({"image": "a", "healthcheck": {"test": ["NONE"], "intervalSeconds": -1}}, "healthcheck.intervalSeconds must be a number of seconds")
    bad({"image": "a", "healthcheck": {"test": ["NONE"], "bogus": 1}}, "unknown field healthcheck.bogus")
    check = {"test": ["CMD-SHELL", "curl -f x"], "intervalSeconds": 0.5, "timeoutSeconds": 3, "startPeriodSeconds": 10, "retries": 2}
    assert validate_spec({"image": "a", "healthcheck": check})["healthcheck"]["retries"] == 2
    bad({"image": "a", "stopSignal": "term"}, "stopSignal must be a signal name")
    bad({"image": "a", "stopTimeoutSeconds": 2147483648}, "stopTimeoutSeconds must be a whole number from 0 to 2147483647")
    assert validate_spec({"image": "a", "stopTimeoutSeconds": 2147483647})["stopTimeoutSeconds"] == 2147483647
    assert_matches(validate_spec({"image": "a", "stopSignal": "SIGQUIT", "stopTimeoutSeconds": 0}), {"stopSignal": "SIGQUIT", "stopTimeoutSeconds": 0})


def test_validation_flags_log_sysctls_capabilities_devices_modes_and_platform() -> None:
    bad({"image": "a", "tty": "yes"}, "tty must be true or false")
    bad({"image": "a", "logOptions": {"a": 1}}, "logOptions must be an object of strings")
    bad({"image": "a", "capAdd": ["net admin"]}, "capAdd[0] must be a capability name")
    bad({"image": "a", "devices": [{"host": "dev/x"}]}, "devices[0].host must be an absolute path")
    bad({"image": "a", "devices": [{"host": "/dev/x", "permissions": "rx"}]}, "devices[0].permissions must be some of r, w and m")
    bad({"image": "a", "platform": "arm64"}, "platform must be like linux/arm64")
    spec = validate_spec({
        "image": "a", "platform": "linux/arm64/v8", "init": True, "readOnlyRootfs": True, "autoRemove": True, "privileged": False, "sysctls": {"net.x": "1"},
        "securityOpt": ["seccomp=unconfined"], "pidMode": "host",
    })
    assert_matches(spec, {"init": True, "pidMode": "host"})


# -- bind mount and privileged rules -------------------------------------------------------------------------------------


def test_paths_are_normalized_as_text_and_a_path_that_climbs_above_root_is_refused() -> None:
    assert normalize_host_path("/srv//data/./x/../y/") == "/srv/data/y"
    assert normalize_host_path("/") == "/"
    assert normalize_host_path("/..") is None
    assert normalize_host_path("/a/../..") is None
    assert normalize_host_path("rel") is None


def test_a_source_is_allowed_when_it_is_an_allowed_folder_or_under_one() -> None:
    allowed = ["/srv", "/data/"]
    for ok in ["/srv", "/srv/", "/srv/a/b", "/srv/a/../b", "/data/x"]:
        assert bind_allowed(ok, allowed) is True, ok
    for no in ["/srvx", "/srv/../etc", "/", "/dat", "/etc", "/..", "srv"]:
        assert bind_allowed(no, allowed) is False, no
    assert bind_allowed("/anything", ["/"]) is True
    assert bind_allowed("/srv", []) is False


# -- the options of docker run / create / update ------------------------------------------------------------------------


def parse(line: str, mode: str = "run") -> Any:
    verb = "run" if mode == "run" else "update"
    return parse_options(words_after_verb(split_shell_words(f"docker {verb} {line}"), verb)["words"], mode)


def raises(fn: Callable[[], Any], text: str) -> None:
    with pytest.raises(DockerError, match=re.escape(text)):
        fn()


def test_sizes_take_b_k_m_g_and_durations_ms_s_m_h() -> None:
    assert [parse_size(s) for s in ["512", "1k", "1kb", "2m", "1.5g", "10b"]] == [512, 1024, 1024, 2097152, 1610612736, 10]
    assert parse_size("-1", True) == -1
    raises(lambda: parse_size("-1"), "invalid size -1")
    raises(lambda: parse_size("x"), "invalid size x")
    assert [parse_duration(s) for s in ["500ms", "30s", "2m", "1h", "0"]] == [0.5, 30, 120, 3600, 0]
    raises(lambda: parse_duration("5"), "invalid duration 5")


def test_publish_ip_public_private_proto_with_the_ipv6_ip_in_brackets() -> None:
    assert parse_publish("80") == {"private": 80}
    assert parse_publish("8080:80") == {"private": 80, "public": 8080}
    assert parse_publish("127.0.0.1:8080:80/udp") == {"private": 80, "public": 8080, "ip": "127.0.0.1", "type": "udp"}
    assert parse_publish("127.0.0.1::80") == {"private": 80, "ip": "127.0.0.1"}
    assert parse_publish("[::1]:8080:80") == {"private": 80, "public": 8080, "ip": "::1"}
    for text in ["a:b", "1:2:3:4", "[::1", "8080-8090:80"]:
        raises(lambda: parse_publish(text), "invalid publish")


def test_volume_a_source_starting_with_a_slash_is_a_bind_else_a_volume() -> None:
    assert parse_volume("/data") == {"type": "volume", "destination": "/data"}
    assert parse_volume("vol:/data") == {"type": "volume", "source": "vol", "destination": "/data"}
    assert parse_volume("/srv/a:/data:ro") == {"type": "bind", "source": "/srv/a", "destination": "/data", "readOnly": True}
    assert parse_volume("vol:/data:rw") == {"type": "volume", "source": "vol", "destination": "/data"}
    raises(lambda: parse_volume("a:b:c:d"), "invalid volume")
    raises(lambda: parse_volume("a:/b:z"), "unknown volume option z")


def test_mount_option() -> None:
    assert parse_mount("type=bind,source=/a,target=/b,readonly") == {"type": "bind", "source": "/a", "destination": "/b", "readOnly": True}
    assert parse_mount("src=v,dst=/b") == {"type": "volume", "source": "v", "destination": "/b"}
    assert parse_mount("type=tmpfs,target=/t,tmpfs-size=1m") == {"type": "tmpfs", "destination": "/t", "tmpfsSizeBytes": 1048576}
    raises(lambda: parse_mount("type=bind,nope=1"), "unknown mount option nope")


def test_restart_name_and_retries() -> None:
    assert parse_restart("always") == {"restartPolicy": "always"}
    assert parse_restart("on-failure:3") == {"restartPolicy": "on-failure", "maxRetries": 3}
    raises(lambda: parse_restart("always:3"), "a retry count only applies")
    raises(lambda: parse_restart("x"), "invalid restart policy x")


def test_options_go_before_the_image_and_everything_after_it_is_the_command() -> None:
    r = parse('--name web -p 8080:80 nginx:1.27 nginx -g "daemon off;" --not-an-option -x')
    assert_matches(r.spec, {"name": "web", "ports": [{"private": 80, "public": 8080}]})
    assert r.positionals == ["nginx:1.27", "nginx", "-g", "daemon off;", "--not-an-option", "-x"]
    assert parse("-- nginx --name x").positionals == ["nginx", "--name", "x"]


def test_equals_form_short_clusters_attached_values_and_quoted_values() -> None:
    r = parse('--name=web -dit -p8080:80 -e "A=b c" -l team=web alpine')
    assert_matches(r.spec, {"name": "web", "tty": True, "openStdin": True, "ports": [{"private": 80, "public": 8080}], "env": ["A=b c"], "labels": {"team": "web"}})
    assert r.positionals == ["alpine"]


def test_every_option_of_the_contract_maps_to_its_spec_field() -> None:
    r = parse(
        "--name n -p 1:2 -P -e A=1 -l a=b -v /h:/c:ro -v vol:/v --mount type=volume,source=m,target=/m --tmpfs /t:size=1m --network n1 --network-alias al --ip 10.0.0.2 --ip6 fd00::2 --dns 1.1.1.1 --dns-search s --dns-option o "
        "--add-host h:1.2.3.4 --restart on-failure:2 -m 64m --memory-reservation 32m --memory-swap -1 --cpus 1.5 --cpu-shares 10 --cpuset-cpus 0-1 --pids-limit 5 --shm-size 1g --ulimit nofile=1:2 --ulimit core=3 "
        '--health-cmd "true" --health-interval 5s --health-timeout 1s --health-start-period 2s --health-retries 4 --stop-signal SIGINT --stop-timeout 7 --init --read-only --rm --log-driver syslog --log-opt a=b --sysctl net.x=1 '
        "--cap-add NET_ADMIN --cap-drop ALL --privileged --device /dev/a:/dev/b:r --security-opt x --pid host --ipc host --userns host --cgroupns host --platform linux/arm64 -w /w -u me -h host --domainname d.io --entrypoint sh -t -i -d --pull always img",
    )
    assert r.pull == "always"
    assert r.positionals == ["img"]
    assert r.spec == {
        "name": "n", "ports": [{"private": 2, "public": 1}], "publishAll": True, "env": ["A=1"], "labels": {"a": "b"},
        "mounts": [
            {"type": "bind", "source": "/h", "destination": "/c", "readOnly": True}, {"type": "volume", "source": "vol", "destination": "/v"},
            {"type": "volume", "source": "m", "destination": "/m"}, {"type": "tmpfs", "destination": "/t", "tmpfsSizeBytes": 1048576},
        ],
        "networks": [{"name": "n1", "aliases": ["al"], "ipv4Address": "10.0.0.2", "ipv6Address": "fd00::2"}], "dns": ["1.1.1.1"], "dnsSearch": ["s"], "dnsOptions": ["o"], "extraHosts": ["h:1.2.3.4"],
        "restartPolicy": "on-failure", "maxRetries": 2, "memoryBytes": 67108864, "memoryReservationBytes": 33554432, "memorySwapBytes": -1, "cpus": 1.5, "cpuShares": 10, "cpusetCpus": "0-1",
        "pidsLimit": 5, "shmSizeBytes": 1073741824, "ulimits": [{"name": "nofile", "soft": 1, "hard": 2}, {"name": "core", "soft": 3, "hard": 3}],
        "healthcheck": {"test": ["CMD-SHELL", "true"], "intervalSeconds": 5, "timeoutSeconds": 1, "startPeriodSeconds": 2, "retries": 4}, "stopSignal": "SIGINT", "stopTimeoutSeconds": 7,
        "init": True, "readOnlyRootfs": True, "autoRemove": True, "logDriver": "syslog", "logOptions": {"a": "b"}, "sysctls": {"net.x": "1"}, "capAdd": ["NET_ADMIN"], "capDrop": ["ALL"],
        "privileged": True, "devices": [{"host": "/dev/a", "container": "/dev/b", "permissions": "r"}], "securityOpt": ["x"], "pidMode": "host", "ipcMode": "host", "usernsMode": "host",
        "cgroupnsMode": "host", "platform": "linux/arm64", "workdir": "/w", "user": "me", "hostname": "host", "domainname": "d.io", "entrypoint": ["sh"], "tty": True, "openStdin": True,
    }


def test_network_option_first_is_the_mode_or_first_network_and_no_healthcheck() -> None:
    assert parse("--network host i").spec == {"networkMode": "host"}
    assert parse("--network bridge i").spec == {"networkMode": "bridge"}
    assert parse("--network a --network b i").spec == {"networks": [{"name": "a"}, {"name": "b"}]}
    assert parse("--no-healthcheck i").spec == {"healthcheck": {"test": ["NONE"]}}
    raises(lambda: parse("--no-healthcheck --health-cmd x i"), "--no-healthcheck cannot be combined")
    raises(lambda: parse("--health-retries 3 i"), "the --health options need --health-cmd")
    raises(lambda: parse("--ip 10.0.0.1 i"), "need a network")


def test_env_file_unknown_options_missing_values_and_bad_numbers_are_400() -> None:
    raises(lambda: parse("--env-file f i"), "--env-file is not supported")
    raises(lambda: parse("--bogus i"), "unknown option --bogus")
    raises(lambda: parse("-z i"), "unknown option -z")
    raises(lambda: parse("--name"), "option --name needs a value")
    raises(lambda: parse("--privileged=maybe i"), "option --privileged takes no value")
    raises(lambda: parse("--pull sometimes i"), "--pull must be missing, always or never")
    raises(lambda: parse("--cpus fast i"), "--cpus must be a number")
    raises(lambda: parse("--pids-limit 1.5 i"), "--pids-limit must be a whole number")


def test_docker_update_has_only_the_in_place_options() -> None:
    r = parse("--memory 512m toolbox --restart always --cpus 2", "update")
    assert r.spec == {"memoryBytes": 536870912, "restartPolicy": "always", "cpus": 2}
    assert r.positionals == ["toolbox"]
    assert r.options == 3
    raises(lambda: parse("--name x toolbox", "update"), "unknown option --name")
    raises(lambda: parse("-p 1:2 toolbox", "update"), "unknown option -p")


def test_the_host_before_the_verb_is_read_from_the_raw_line() -> None:
    assert words_after_verb(split_shell_words("docker --host prod run --name x img"), "run") == {"host": "prod", "words": ["--name", "x", "img"]}
    assert words_after_verb(split_shell_words("docker --host=prod create img"), "create") == {"host": "prod", "words": ["img"]}
    # a word equal to the verb inside the command is not the verb
    assert words_after_verb(split_shell_words("docker run --name run img run"), "run")["words"] == ["--name", "run", "img", "run"]


# -- the engine mapping --------------------------------------------------------------------------------------------------


def test_maps_every_field_of_the_spec_to_the_create_call_and_sends_nothing_else() -> None:
    spec = validate_spec({
        "name": "full", "image": "nginx", "command": ["a", "b"], "entrypoint": [""], "workdir": "/w", "user": "u:g", "hostname": "h", "domainname": "d.io", "env": ["A=1"], "labels": {"k": "v"},
        "tty": True, "openStdin": True, "ports": [{"private": 80, "public": 8080, "ip": "127.0.0.1"}, {"private": 80, "type": "udp"}, {"private": 443, "public": 0}], "publishAll": True,
        "mounts": [
            {"type": "bind", "source": "/srv//x/", "destination": "/b", "readOnly": True}, {"type": "volume", "source": "v", "destination": "/v"}, {"type": "volume", "destination": "/anon"},
            {"type": "tmpfs", "destination": "/t", "tmpfsSizeBytes": 1024},
        ],
        "networks": [{"name": "n1", "aliases": ["a1"], "ipv4Address": "10.0.0.5"}, {"name": "n2"}], "dns": ["1.1.1.1"], "dnsSearch": ["s"], "dnsOptions": ["o"], "extraHosts": ["h:1.2.3.4"],
        "restartPolicy": "on-failure", "maxRetries": 3, "memoryBytes": 10485760, "memoryReservationBytes": 5242880, "memorySwapBytes": -1, "cpus": 1.5, "cpuShares": 100, "cpusetCpus": "0",
        "pidsLimit": 10, "shmSizeBytes": 2048, "ulimits": [{"name": "nofile", "soft": 1, "hard": 2}],
        "healthcheck": {"test": ["CMD-SHELL", "x"], "intervalSeconds": 1.5, "timeoutSeconds": 2, "startPeriodSeconds": 3, "retries": 4}, "stopSignal": "SIGINT", "stopTimeoutSeconds": 9,
        "init": True, "readOnlyRootfs": True, "autoRemove": True, "logDriver": "syslog", "logOptions": {"a": "b"}, "sysctls": {"s": "1"}, "capAdd": ["NET_ADMIN"], "capDrop": ["ALL"], "privileged": True,
        "devices": [{"host": "/dev/a"}, {"host": "/dev/b", "container": "/dev/c", "permissions": "r"}], "securityOpt": ["x"], "pidMode": "host", "ipcMode": "host", "usernsMode": "host",
        "cgroupnsMode": "host", "platform": "linux/arm64",
    })
    m = map_spec(spec)
    assert m["name"] == "full"
    assert m["platform"] == "linux/arm64"
    assert m["config"] == {
        "Image": "nginx:latest", "Cmd": ["a", "b"], "Entrypoint": [""], "WorkingDir": "/w", "User": "u:g", "Hostname": "h", "Domainname": "d.io", "Env": ["A=1"], "Labels": {"k": "v"}, "Tty": True,
        "OpenStdin": True, "AttachStdin": False, "ExposedPorts": {"80/tcp": {}, "80/udp": {}, "443/tcp": {}},
        "Healthcheck": {"Test": ["CMD-SHELL", "x"], "Interval": 1_500_000_000, "Timeout": 2_000_000_000, "StartPeriod": 3_000_000_000, "Retries": 4}, "StopSignal": "SIGINT", "StopTimeout": 9,
    }
    assert m["hostConfig"] == {
        "PortBindings": {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8080"}], "80/udp": [{"HostIp": "", "HostPort": ""}], "443/tcp": [{"HostIp": "", "HostPort": ""}]}, "PublishAllPorts": True,
        "Mounts": [
            {"Type": "bind", "Source": "/srv/x", "Target": "/b", "ReadOnly": True}, {"Type": "volume", "Source": "v", "Target": "/v"}, {"Type": "volume", "Target": "/anon"},
            {"Type": "tmpfs", "Target": "/t", "TmpfsOptions": {"SizeBytes": 1024}},
        ],
        "NetworkMode": "n1", "Dns": ["1.1.1.1"], "DnsSearch": ["s"], "DnsOptions": ["o"], "ExtraHosts": ["h:1.2.3.4"], "RestartPolicy": {"Name": "on-failure", "MaximumRetryCount": 3}, "Memory": 10485760,
        "MemoryReservation": 5242880, "MemorySwap": -1, "NanoCpus": 1_500_000_000, "CpuShares": 100, "CpusetCpus": "0", "PidsLimit": 10, "ShmSize": 2048,
        "Ulimits": [{"Name": "nofile", "Soft": 1, "Hard": 2}], "Init": True, "ReadonlyRootfs": True, "AutoRemove": True, "LogConfig": {"Type": "syslog", "Config": {"a": "b"}}, "Sysctls": {"s": "1"},
        "CapAdd": ["NET_ADMIN"], "CapDrop": ["ALL"], "Privileged": True,
        "Devices": [{"PathOnHost": "/dev/a", "PathInContainer": "/dev/a", "CgroupPermissions": "rwm"}, {"PathOnHost": "/dev/b", "PathInContainer": "/dev/c", "CgroupPermissions": "r"}],
        "SecurityOpt": ["x"], "PidMode": "host", "IpcMode": "host", "UsernsMode": "host", "CgroupnsMode": "host",
    }
    assert m["networking"] == {"EndpointsConfig": {"n1": {"Aliases": ["a1"], "IPAMConfig": {"IPv4Address": "10.0.0.5"}}}}
    assert m["extraNetworks"] == [{"name": "n2"}]


def test_a_minimal_spec_sends_the_image_and_attach_stdin_false_and_an_empty_host_config() -> None:
    m = map_spec(validate_spec({"image": "busybox"}))
    assert (m["config"], m["hostConfig"], m["extraNetworks"], m["networking"], m["name"], m["platform"]) == ({"Image": "busybox:latest", "AttachStdin": False}, {}, [], None, None, None)
    # a digest is kept, a registry port is not a tag
    assert map_spec(validate_spec({"image": "reg:5000/app"}))["config"]["Image"] == "reg:5000/app:latest"
    assert map_spec(validate_spec({"image": "app@sha256:abc"}))["config"]["Image"] == "app@sha256:abc"


def test_the_first_network_is_the_mode_or_the_network_the_mode_names() -> None:
    assert map_spec(validate_spec({"image": "a", "networks": [{"name": "x"}, {"name": "y"}]}))["hostConfig"]["NetworkMode"] == "x"
    named = map_spec(validate_spec({"image": "a", "networkMode": "y", "networks": [{"name": "x"}, {"name": "y", "aliases": ["q"]}]}))
    assert named["hostConfig"]["NetworkMode"] == "y"
    assert named["networking"] == {"EndpointsConfig": {"y": {"Aliases": ["q"]}}}
    assert named["extraNetworks"] == [{"name": "x"}]
    assert map_spec(validate_spec({"image": "a", "networkMode": "host"}))["hostConfig"]["NetworkMode"] == "host"


# -- the spec of a container ---------------------------------------------------------------------------------------------


def test_the_spec_read_leaves_out_what_the_image_or_the_engine_sets_and_masks_secrets(start: Callable[..., Ctx]) -> None:
    a = start()
    body = a.get("/admin/containers/toolbox/spec").json()
    spec = body["spec"]
    assert [body["host"], body["stack"], body["editable"]] == ["local", None, True]
    assert spec["env"] == ["API_KEY=••••••", "LOG_LEVEL=debug"]
    assert "hostname" not in spec
    assert "networkMode" not in spec
    assert "memorySwapBytes" not in spec  # twice the memory: the engine's
    assert spec["entrypoint"] == ["sleep"]
    assert [[m["type"], m.get("source"), m["destination"], m.get("readOnly", False)] for m in spec["mounts"]] == [
        ["volume", ANON_VOLUME, "/cache", False], ["volume", "tools_data", "/data", False], ["tmpfs", None, "/scratch", False], ["bind", "/srv/tools", "/srv/tools", True],
    ]
    assert spec["cpus"] == 0.5
    assert "very-secret" not in a.get("/admin/containers/toolbox/spec").text


def test_a_protected_or_stack_container_is_not_editable_with_the_reason_a_hidden_one_is_404(start: Callable[..., Ctx]) -> None:
    a = start(settings={"protect": ["postgres*"], "hide": ["internal-*"]})
    assert_matches(a.get("/admin/containers/postgres-prod/spec").json(), {"editable": False, "reason": "container postgres-prod is protected", "stack": None})
    assert_matches(a.get("/admin/containers/web/spec").json(), {"editable": False, "reason": "container web belongs to stack shop; change the stack's compose file", "stack": "shop"})
    assert a.get("/admin/containers/internal-agent/spec").status_code == 404
    assert a.get("/admin/containers/nope/spec").status_code == 404
    # the compose labels are not part of the spec: they cannot be set
    assert a.get("/admin/containers/web/spec").json()["spec"].get("labels", {}) == {}


def test_a_container_created_from_a_spec_reads_back_as_that_spec_and_applying_a_spec_read_changes_nothing(start: Callable[..., Ctx]) -> None:
    a = start(settings={"bind_mounts": ["/srv"], "allow_privileged": True})
    wanted = {
        "name": "roundtrip", "image": "nginx:1.27", "command": ["nginx", "-g", "daemon off;", "-q"], "workdir": "/work", "user": "nobody", "env": ["MODE=test", "DB_PASSWORD=s3cret"],
        "labels": {"team": "web"}, "tty": True, "ports": [{"private": 80, "public": 8081, "ip": "127.0.0.1"}, {"private": 53, "type": "udp"}],
        "mounts": [
            {"type": "volume", "source": "rt_data", "destination": "/data"}, {"type": "bind", "source": "/srv/x", "destination": "/x", "readOnly": True},
            {"type": "tmpfs", "destination": "/t", "tmpfsSizeBytes": 2097152},
        ],
        "networks": [{"name": "shop_default", "aliases": ["rt"]}, {"name": "backnet"}], "dns": ["1.1.1.1"], "restartPolicy": "on-failure", "maxRetries": 2, "memoryBytes": 67108864, "cpus": 2,
        "pidsLimit": 20, "ulimits": [{"name": "nofile", "soft": 1, "hard": 2}], "healthcheck": {"test": ["CMD-SHELL", "true"], "intervalSeconds": 10, "retries": 2}, "stopSignal": "SIGINT",
        "stopTimeoutSeconds": 5, "init": True, "logDriver": "local", "logOptions": {"max-size": "1m"}, "capAdd": ["NET_ADMIN"], "privileged": True,
    }
    op = a.create(wanted)
    assert op["state"] == "done", op.get("error")
    spec = a.spec_of("roundtrip")
    env = ["MODE=test", "DB_PASSWORD=s3cret"]
    assert changed_fields(validate_spec({**wanted, "env": env}), validate_spec({**spec, "env": env})) == []
    assert spec["env"] == ["MODE=test", "DB_PASSWORD=••••••"]
    # sending the spec read back unchanged (the secret still masked) changes nothing: an in-place no-op, no engine change
    start_at = len(a.h.engine.requests)
    same = a.edit("roundtrip", lambda s: s)
    assert_matches(same, {"state": "done", "message": "updated in place"})
    assert a.changes(start_at) == []


# -- create --------------------------------------------------------------------------------------------------------------


def test_create_and_start_the_image_is_looked_up_the_container_created_with_its_name_and_body_then_started(start: Callable[..., Ctx]) -> None:
    a = start()
    start_at = len(a.h.engine.requests)
    op = a.create({"name": "demo", "image": "nginx:1.27", "ports": [{"private": 80, "public": 8081}], "env": ["MODE=test"]})
    assert_matches(op, {"kind": "container-create", "title": "Create demo", "state": "done", "message": "created demo", "host": "local"})
    assert_matches(op["result"]["container"], {"name": "demo", "state": "running", "image": "nginx:1.27", "ports": [{"ip": "0.0.0.0", "private": 80, "public": 8081, "type": "tcp"}]})
    seen = a.h.engine.requests[start_at:]
    assert "/images/nginx:1.27/json" in [unquote(r["path"]) for r in seen]
    created = next(r for r in seen if r["path"] == "/containers/create")
    assert created["query"] == {"name": "demo"}
    assert created["body"] == {
        "Image": "nginx:1.27", "Env": ["MODE=test"], "AttachStdin": False, "ExposedPorts": {"80/tcp": {}}, "HostConfig": {"PortBindings": {"80/tcp": [{"HostIp": "", "HostPort": "8081"}]}},
    }
    assert a.changes(start_at) == ["POST /containers/create?name=demo", f"POST /containers/{op['result']['container']['id']}/start"]


def test_start_false_leaves_it_created_an_unnamed_container_gets_the_engine_name(start: Callable[..., Ctx]) -> None:
    a = start()
    op = a.create({"image": "alpine:3.20", "command": ["sleep", "30"]}, start=False)
    assert_matches(op["result"]["container"], {"name": "fake_1", "state": "created"})
    assert a.calls("POST", "/containers/create")[0]["query"] == {}
    assert a.calls("POST", "/containers/create")[0]["body"]["Cmd"] == ["sleep", "30"]
    assert [r for r in a.calls("POST", "/containers/") if r["path"].endswith("/start")] == []


def test_pull_missing_pulls_only_when_the_host_lacks_the_image_always_pulls_never_fails_without_it(start: Callable[..., Ctx]) -> None:
    a = start()
    op = a.create({"name": "p1", "image": "nginx:1.27"})
    assert op["state"] == "done"
    assert a.calls("POST", "/images/create") == []
    op = a.create({"name": "p2", "image": "nginx:1.26"})
    assert op["state"] == "done", op.get("error")
    assert [r["query"] for r in a.calls("POST", "/images/create")] == [{"fromImage": "nginx", "tag": "1.26"}]
    # the pulled image is there now
    b = start()
    op = b.create({"name": "p3", "image": "nginx:1.27"}, pull="always")
    assert op["state"] == "done"
    assert len(b.calls("POST", "/images/create")) == 1
    op = b.create({"name": "p4", "image": "nginx:1.25"}, pull="never")
    assert_matches(op, {"state": "failed", "error": "image nginx:1.25 is not on host local"})
    assert len(b.calls("POST", "/containers/create")) == 1


def test_a_pull_reports_its_progress_and_the_step_on_the_operation_and_the_events(start: Callable[..., Ctx]) -> None:
    a = start()
    a.h.engine.hold_pulls()
    res = a.post("/admin/containers", {"spec": {"name": "slow", "image": "nginx:1.26"}})
    assert res.status_code == 202
    op_id = res.json()["operation"]["id"]
    until(lambda: a.get(f"/operations/{op_id}").json()["operation"]["progress"] is not None)
    running = a.get(f"/operations/{op_id}").json()["operation"]
    assert running["state"] == "running"
    assert re.search(r"^pulling nginx:1.26|Downloading|Pulling", running["message"])
    assert running["progress"]["total"] > 0
    a.h.engine.release_pulls()
    done = a.wait(op_id)
    assert_matches(done, {"state": "done", "message": "created slow", "progress": None})
    assert len([e for e in a.h.events if e.type == "docker:operation"]) > 1


def test_a_failed_pull_fails_the_operation_with_the_engine_message_nothing_is_created(start: Callable[..., Ctx]) -> None:
    a = start()
    op = a.create({"image": "nothing/here:1"})
    assert op["state"] == "failed"
    assert "pull access denied" in op["error"]
    assert a.calls("POST", "/containers/create") == []


def test_a_failed_start_leaves_the_created_container_and_carries_the_result(start: Callable[..., Ctx]) -> None:
    a = start(engine={"fail_created_start": True})
    op = a.create({"name": "boom", "image": "nginx:1.27"})
    assert op["state"] == "failed"
    assert "port is already allocated" in op["error"]
    assert_matches(op["result"]["container"], {"name": "boom", "state": "created"})
    assert a.calls("DELETE", "/containers/") == []


def test_the_other_networks_are_connected_before_the_start_the_first_one_is_used_at_create(start: Callable[..., Ctx]) -> None:
    a = start()
    start_at = len(a.h.engine.requests)
    op = a.create({"name": "nets", "image": "nginx:1.27", "networks": [{"name": "shop_default", "aliases": ["app"]}, {"name": "backnet", "ipv4Address": "10.9.0.4"}]})
    assert op["state"] == "done", op.get("error")
    container_id = op["result"]["container"]["id"]
    created = a.calls("POST", "/containers/create")[0]
    assert created["body"]["HostConfig"]["NetworkMode"] == "shop_default"
    assert created["body"]["NetworkingConfig"] == {"EndpointsConfig": {"shop_default": {"Aliases": ["app"]}}}
    assert a.changes(start_at) == ["POST /containers/create?name=nets", "POST /networks/backnet/connect", f"POST /containers/{container_id}/start"]
    assert a.calls("POST", "/networks/backnet/connect")[0]["body"] == {"Container": container_id, "EndpointConfig": {"IPAMConfig": {"IPv4Address": "10.9.0.4"}}}


def test_a_network_that_cannot_be_connected_removes_the_container_again_and_fails(start: Callable[..., Ctx]) -> None:
    a = start(engine={"fail_requests": [{"method": "POST", "path": re.compile(r"/networks/backnet/connect"), "message": "endpoint is not available"}]})
    op = a.create({"name": "nets", "image": "nginx:1.27", "networks": [{"name": "shop_default"}, {"name": "backnet"}]})
    assert_matches(op, {"state": "failed", "error": "endpoint is not available"})
    assert "result" not in op
    assert [r["query"] for r in a.calls("DELETE", "/containers/")] == [{"force": "1", "v": "0"}]


def test_create_is_202_with_the_operation_listed_by_operations_the_body_must_be_an_object_with_a_spec(start: Callable[..., Ctx]) -> None:
    a = start()
    res = a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "name": "listed"}})
    assert res.status_code == 202
    assert_matches(res.json()["operation"], {"kind": "container-create", "state": "running"})
    op_id = res.json()["operation"]["id"]
    a.wait(op_id)
    assert [o["id"] for o in a.get("/operations").json()["operations"]] == [op_id]
    assert a.post("/admin/containers", {"start": True}).json() == {"error": "spec must be an object"}
    assert a.post("/admin/containers", {"spec": {"image": "a"}, "start": "yes"}).json() == {"error": "start must be true or false"}
    assert a.post("/admin/containers", {"spec": {"image": "a"}, "pull": "sometimes"}).json() == {"error": "pull must be missing, always or never"}
    assert a.post("/admin/containers", []).json()["error"]


# -- the rules of the settings and the names -----------------------------------------------------------------------------


def test_bind_mounts_empty_refuses_outside_the_list_is_refused_under_it_is_allowed(start: Callable[..., Ctx]) -> None:
    a = start()

    def bind(source: str) -> dict[str, Any]:
        return {"image": "nginx:1.27", "mounts": [{"type": "bind", "source": source, "destination": "/x"}]}

    res = a.post("/admin/containers", {"spec": bind("/srv/data")})
    assert (res.status_code, res.json()) == (400, {"error": "bind mounts are not allowed (see the bindMounts setting)"})
    b = start(settings={"bind_mounts": ["/srv", "/data/shared/"]})
    res = b.post("/admin/containers", {"spec": bind("/etc")})
    assert (res.status_code, res.json()) == (400, {"error": "bind mount /etc is outside the allowed folders"})
    assert "outside the allowed folders" in b.post("/admin/containers", {"spec": bind("/srv/../etc")}).json()["error"]
    assert "outside" in b.post("/admin/containers", {"spec": bind("/srvx")}).json()["error"]
    assert "outside" in b.post("/admin/containers", {"spec": bind("/..")}).json()["error"]
    for source in ["/srv", "/srv/a/../b", "/data/shared/x//y/"]:
        assert b.create(bind(source), start=False)["state"] == "done", source
    # what the engine received is the normalized source
    assert [r["body"]["HostConfig"]["Mounts"][0]["Source"] for r in b.calls("POST", "/containers/create")] == ["/srv", "/srv/b", "/data/shared/x/y"]
    # tmpfs and volumes never need the setting
    c = start()
    assert c.create({"image": "nginx:1.27", "mounts": [{"type": "tmpfs", "destination": "/t"}, {"type": "volume", "source": "v", "destination": "/v"}]}, start=False)["state"] == "done"


def test_allow_privileged_every_field_of_the_list_is_refused_with_its_own_name_allowed_with_the_setting(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})
    refused: list[tuple[str, dict[str, Any]]] = [
        ("privileged", {"privileged": True}), ("capAdd", {"capAdd": ["NET_ADMIN"]}), ("devices", {"devices": [{"host": "/dev/fuse"}]}), ("securityOpt", {"securityOpt": ["seccomp=unconfined"]}),
        ("networkMode", {"networkMode": "host"}), ("pidMode", {"pidMode": "host"}), ("ipcMode", {"ipcMode": "host"}), ("usernsMode", {"usernsMode": "host"}), ("cgroupnsMode", {"cgroupnsMode": "host"}),
    ]
    for field, extra in refused:
        assert [field, a.post("/admin/containers", {"spec": {"image": "nginx:1.27", **extra}}).json()] == [field, {"error": f"{field} needs the allowPrivileged setting"}]
    # values that do not give power are fine
    op = a.create({"image": "nginx:1.27", "privileged": False, "capDrop": ["ALL"], "pidMode": "container:web", "ipcMode": "private", "networkMode": "bridge"}, start=False)
    assert op["state"] == "done"
    b = start(settings={"allow_privileged": True})
    for field, extra in refused:
        op = b.create({"image": "nginx:1.27", **extra}, start=False)
        assert [field, op["state"], op.get("error")] == [field, "done", None]


def test_a_name_that_a_hide_or_protect_pattern_would_match_or_labels_a_label_pattern_would_match_is_409(start: Callable[..., Ctx]) -> None:
    a = start(settings={"hide": ["internal-*"], "protect": ["postgres*", "label:keep=yes"]})
    for spec in [{"name": "internal-x", "image": "a"}, {"name": "postgres-2", "image": "a"}, {"name": "ok", "image": "a", "labels": {"keep": "yes"}}]:
        res = a.post("/admin/containers", {"spec": spec})
        assert [res.status_code, res.json()["error"]] == [409, f"container {spec['name']} would be hidden or protected"]
    assert a.create({"name": "fine", "image": "nginx:1.27", "labels": {"keep": "no"}}, start=False)["state"] == "done"
    assert len(a.calls("POST", "/containers/create")) == 1
    # an unnamed container is checked by its labels only
    res = a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "labels": {"keep": "yes"}}})
    assert [res.status_code, res.json()["error"]] == [409, "container nginx:1.27 would be hidden or protected"]


def test_an_existing_container_with_the_name_hidden_ones_too_is_409_an_unknown_network_is_404(start: Callable[..., Ctx]) -> None:
    a = start(settings={"hide": ["label:qodalis.hidden"]})
    res = a.post("/admin/containers", {"spec": {"name": "web", "image": "nginx:1.27"}})
    assert [res.status_code, res.json()["error"]] == [409, "a container named web already exists"]
    res = a.post("/admin/containers", {"spec": {"name": "internal-agent", "image": "nginx:1.27"}})
    assert [res.status_code, res.json()["error"]] == [409, "a container named internal-agent already exists"]
    res = a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networks": [{"name": "shop_default"}, {"name": "nope"}]}})
    assert [res.status_code, res.json()["error"]] == [404, "no such network: nope"]
    res = a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networkMode": "ghost"}})
    assert [res.status_code, res.json()["error"]] == [404, "no such network: ghost"]
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networkMode": "container:web"}}).status_code == 202


def test_one_operation_per_container_name_a_second_create_or_edit_is_409(start: Callable[..., Ctx]) -> None:
    a = start()
    a.h.engine.hold_pulls()
    first = a.post("/admin/containers", {"spec": {"name": "busy", "image": "nginx:1.26"}})
    assert first.status_code == 202
    assert a.post("/admin/containers", {"spec": {"name": "busy", "image": "nginx:1.27"}}).json() == {"error": "container busy is already being updated"}
    # another name is fine; an unnamed container never clashes
    assert a.post("/admin/containers", {"spec": {"name": "other", "image": "nginx:1.27"}}).status_code == 202
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27"}}).status_code == 202
    # an edit that renames onto a name an operation holds
    spec = a.get("/admin/containers/toolbox/spec").json()["spec"]
    assert a.put("/admin/containers/toolbox", {"spec": {**spec, "name": "busy"}}).json() == {"error": "container busy is already being updated"}
    # two edits of one container: the second finds the first running (its pull is held)
    edit = a.put("/admin/containers/toolbox", {"spec": spec, "pull": "always"})
    assert edit.status_code == 202
    # (the name lock answers first: the container itself is being updated)
    assert a.put("/admin/containers/toolbox", {"spec": spec}).json() == {"error": "container toolbox is being updated"}
    # a create onto the name the edit renames to is refused too
    renaming = a.get("/admin/containers/toolbox/spec").json()["spec"]
    assert a.post("/admin/containers", {"spec": {"name": renaming["name"], "image": "nginx:1.27"}}).status_code == 409
    a.h.engine.release_pulls()
    a.wait(first.json()["operation"]["id"])
    a.wait(edit.json()["operation"]["id"])
    # when they are done the names are free again
    assert a.post("/admin/containers", {"spec": {"name": "busy2", "image": "nginx:1.27"}}).status_code == 202


def test_at_most_5_operations_run_at_once_creates_count_towards_the_limit(start: Callable[..., Ctx]) -> None:
    a = start()
    a.h.engine.hold_pulls()
    for i in range(5):
        assert a.post("/admin/containers", {"spec": {"name": f"n{i}", "image": f"nginx:1.2{i}"}}).status_code == 202
    assert a.post("/admin/containers", {"spec": {"name": "n5", "image": "nginx:1.29"}}).json() == {"error": "too many operations are running (5 at most)"}
    a.h.engine.release_pulls()


# -- edit ----------------------------------------------------------------------------------------------------------------


def test_edit_in_place_only_the_restart_policy_and_the_resources_differ(start: Callable[..., Ctx]) -> None:
    a = start()
    start_at = len(a.h.engine.requests)
    op = a.edit("toolbox", lambda s: with_(s, restartPolicy="always", maxRetries=None, memoryBytes=536870912, cpus=1, pidsLimit=200))
    assert_matches(op, {"kind": "container-update", "title": "Update toolbox", "state": "done", "message": "updated in place"})
    assert op["result"]["container"]["name"] == "toolbox"
    toolbox_id = op["result"]["container"]["id"]
    assert a.changes(start_at) == [f"POST /containers/{toolbox_id}/update"]
    assert a.calls("POST", f"/containers/{toolbox_id}/update")[0]["body"] == {"RestartPolicy": {"Name": "always", "MaximumRetryCount": 0}, "Memory": 536870912, "NanoCpus": 1_000_000_000, "PidsLimit": 200}


def test_edit_in_place_each_field_of_the_list_has_its_own_key_a_pids_limit_is_removed_with_minus_one(start: Callable[..., Ctx]) -> None:
    a = start()
    a.edit("toolbox", lambda s: with_(s, restartPolicy="on-failure", maxRetries=7, memoryReservationBytes=1048576, memorySwapBytes=-1, cpuShares=1, cpusetCpus="0", pidsLimit=None))
    assert a.calls("POST", "/containers/")[0]["body"] == {
        "RestartPolicy": {"Name": "on-failure", "MaximumRetryCount": 7}, "MemoryReservation": 1048576, "MemorySwap": -1, "CpuShares": 1, "CpusetCpus": "0", "PidsLimit": -1,
    }


def test_nothing_changed_is_an_in_place_no_op_a_pull_always_recreates_it(start: Callable[..., Ctx]) -> None:
    a = start()
    start_at = len(a.h.engine.requests)
    op = a.edit("toolbox", lambda s: s)
    assert_matches(op, {"state": "done", "message": "updated in place"})
    assert a.changes(start_at) == []
    again = a.edit("toolbox", lambda s: s, pull="always")
    assert_matches(again, {"state": "done", "message": "recreated toolbox"})


def test_removing_a_limit_cannot_be_done_in_place_the_container_is_recreated(start: Callable[..., Ctx]) -> None:
    a = start()
    op = a.edit("toolbox", lambda s: with_(s, memoryBytes=None, memorySwapBytes=None))
    assert op["message"] == "recreated toolbox"
    assert len(a.calls("POST", "/containers/create")) == 1
    assert "Memory" not in a.calls("POST", "/containers/create")[0]["body"]["HostConfig"]


def test_recreate_the_new_container_is_made_next_to_the_old_one_which_is_stopped_renamed_and_removed(start: Callable[..., Ctx]) -> None:
    a = start()
    start_at = len(a.h.engine.requests)
    op = a.edit("toolbox", lambda s: with_(s, workdir="/srv", env=[*s["env"], "EXTRA=1"], ports=[{"private": 22, "public": 2223, "ip": "127.0.0.1"}]))
    assert_matches(op, {"state": "done", "message": "recreated toolbox", "title": "Update toolbox"})
    fresh = op["result"]["container"]
    assert fresh["id"] != OLD_TOOLBOX
    assert_matches(fresh, {"name": "toolbox", "state": "running"})
    assert a.changes(start_at) == [
        "POST /containers/create?name=toolbox-next-000001",
        f"POST /containers/{OLD_TOOLBOX}/stop",
        f"POST /containers/{OLD_TOOLBOX}/rename?name=toolbox-old-000001",
        f"POST /containers/{fresh['id']}/rename?name=toolbox",
        f"POST /containers/{fresh['id']}/start",
        f"DELETE /containers/{OLD_TOOLBOX}",
    ]
    assert a.calls("DELETE", f"/containers/{OLD_TOOLBOX}")[0]["query"] == {"force": "0", "v": "0"}
    # the masked secret kept its value, the spec's fields were applied
    body = a.calls("POST", "/containers/create")[0]["body"]
    assert body["Env"] == ["API_KEY=very-secret", "LOG_LEVEL=debug", "EXTRA=1"]
    assert body["WorkingDir"] == "/srv"
    assert body["HostConfig"]["PortBindings"] == {"22/tcp": [{"HostIp": "127.0.0.1", "HostPort": "2223"}]}


def test_recreate_keeps_what_the_spec_does_not_express_and_drops_what_it_replaces(start: Callable[..., Ctx]) -> None:
    a = start()
    a.edit("toolbox", lambda s: with_(s, workdir="/srv"))
    body = a.calls("POST", "/containers/create")[0]["body"]
    # not expressed by a spec: kept from the old container's configuration
    assert body["HostConfig"]["OomKillDisable"] is True
    assert body["HostConfig"]["GroupAdd"] == ["audio"]
    assert "Binds" not in body["HostConfig"]
    # expressed: replaced by what the spec says (the image's PATH is not sent, the engine merges it)
    assert body["Env"] == ["API_KEY=very-secret", "LOG_LEVEL=debug"]
    assert "Hostname" not in body
    assert [[m["Type"], m.get("Source"), m["Target"]] for m in body["HostConfig"]["Mounts"]] == [
        ["volume", ANON_VOLUME, "/cache"], ["volume", "tools_data", "/data"], ["tmpfs", None, "/scratch"], ["bind", "/srv/tools", "/srv/tools"],
    ]
    assert body["Image"] == "alpine:3.20"
    assert body["Cmd"] == ["infinity"]
    assert body["Entrypoint"] == ["sleep"]


def test_a_rename_is_an_edit_like_any_other(start: Callable[..., Ctx]) -> None:
    a = start()
    op = a.edit("toolbox", lambda s: with_(s, name="toolbox2"))
    assert op["result"]["container"]["name"] == "toolbox2"
    assert a.calls("POST", "/containers/create")[0]["query"] == {"name": "toolbox2-next-000001"}
    # the old one is renamed after its own name, the new one gets the new name
    assert [r["query"]["name"] for r in a.calls("POST", "/containers/") if r["path"].endswith("/rename")] == ["toolbox-old-000001", "toolbox2"]


def test_a_container_that_is_not_running_is_recreated_without_stopping_the_old_one_or_starting_the_new_one(start: Callable[..., Ctx]) -> None:
    a = start()
    a.create({"name": "idle", "image": "nginx:1.27"}, start=False)
    start_at = len(a.h.engine.requests)
    op = a.edit("idle", lambda s: with_(s, workdir="/srv"))
    assert_matches(op, {"state": "done", "message": "recreated idle"})
    assert_matches(op["result"]["container"], {"name": "idle", "state": "created"})
    assert [re.sub(r"[0-9a-f]{64}", "<id>", c) for c in a.changes(start_at)] == [
        "POST /containers/create?name=idle-next-000001", "POST /containers/<id>/rename?name=idle-old-000001", "POST /containers/<id>/rename?name=idle", "DELETE /containers/<id>",
    ]


def test_the_masking_round_trip_keeps_the_value_a_name_the_container_does_not_have_is_400(start: Callable[..., Ctx]) -> None:
    a = start()
    a.edit("toolbox", lambda s: with_(s, workdir="/tmp"))
    assert "API_KEY=very-secret" in a.calls("POST", "/containers/create")[0]["body"]["Env"]
    spec = a.get("/admin/containers/toolbox/spec").json()["spec"]
    res = a.put("/admin/containers/toolbox", {"spec": {**spec, "env": [*spec["env"], "NOPE_TOKEN=••••••"]}})
    assert [res.status_code, res.json()] == [400, {"error": "env NOPE_TOKEN has no value to keep"}]
    # a new value replaces it
    op = a.edit("toolbox", lambda s: with_(s, env=["API_KEY=new-value", "LOG_LEVEL=debug"]))
    assert op["state"] == "done"
    assert a.calls("POST", "/containers/create")[-1]["body"]["Env"] == ["API_KEY=new-value", "LOG_LEVEL=debug"]


def test_restore_a_failed_start_puts_the_old_container_back_and_says_so(start: Callable[..., Ctx]) -> None:
    a = start(engine={"fail_created_start": True})
    start_at = len(a.h.engine.requests)
    op = a.edit("toolbox", lambda s: with_(s, workdir="/srv"))
    assert a.calls("POST", "/containers/create")
    assert op["state"] == "failed"
    assert op["error"] == "driver failed programming external connectivity on endpoint toolbox: Bind for 0.0.0.0:8080 failed: port is already allocated; the old container was restored"
    assert_matches(op["result"]["container"], {"id": OLD_TOOLBOX, "name": "toolbox"})
    sequence = a.changes(start_at)
    assert sequence[:3] == ["POST /containers/create?name=toolbox-next-000001", f"POST /containers/{OLD_TOOLBOX}/stop", f"POST /containers/{OLD_TOOLBOX}/rename?name=toolbox-old-000001"]
    assert re.search(r"/rename\?name=toolbox$", sequence[3]) and re.search(r"/start$", sequence[4])
    assert re.fullmatch(r"DELETE /containers/[0-9a-f]{64}", sequence[5])
    assert sequence[6:] == [f"POST /containers/{OLD_TOOLBOX}/rename?name=toolbox", f"POST /containers/{OLD_TOOLBOX}/start"]
    assert a.calls("DELETE", "/containers/")[0]["query"] == {"force": "1", "v": "0"}
    # the old one is the one and only toolbox again
    listing = a.get("/containers?all=true").json()["containers"]
    assert [c["name"] for c in listing if c["name"].startswith("toolbox")] == ["toolbox"]


def test_restore_a_failure_before_the_old_container_was_touched_does_not_claim_a_restore(start: Callable[..., Ctx]) -> None:
    a = start(engine={"fail_requests": [{"method": "POST", "path": re.compile(r"/networks/backnet/connect"), "message": "endpoint is not available"}]})
    start_at = len(a.h.engine.requests)
    op = a.edit("toolbox", lambda s: with_(s, networks=[{"name": "bridge"}, {"name": "backnet"}]))
    assert_matches(op, {"state": "failed", "error": "endpoint is not available"})
    assert [c for c in a.changes(start_at) if re.search(r"stop|rename", c)] == []
    assert len(a.calls("DELETE", "/containers/")) == 1


def test_restore_a_failed_rename_of_the_old_container_after_it_was_stopped_starts_it_again(start: Callable[..., Ctx]) -> None:
    a = start(engine={"fail_requests": [{"method": "POST", "path": re.compile(r"/containers/[0-9a-f]+/rename"), "message": "rename is not possible"}]})
    start_at = len(a.h.engine.requests)
    op = a.edit("toolbox", lambda s: with_(s, workdir="/srv"))
    assert op["error"] == "rename is not possible; the old container was restored"
    assert op["result"]["container"]["id"] == OLD_TOOLBOX
    sequence = [c for c in a.changes(start_at) if "/rename" not in c]
    assert sequence[:2] == ["POST /containers/create?name=toolbox-next-000001", f"POST /containers/{OLD_TOOLBOX}/stop"]
    assert re.fullmatch(r"DELETE /containers/[0-9a-f]{64}", sequence[2])
    assert sequence[3:] == [f"POST /containers/{OLD_TOOLBOX}/start"]


def test_restore_when_putting_the_old_container_back_fails_too_the_error_says_so(start: Callable[..., Ctx]) -> None:
    a = start(engine={
        "fail_created_start": True,
        "fail_requests": [{"method": "POST", "path": re.compile(r"/containers/bed3af[0-9a-f]+/rename"), "query": {"name": re.compile(r"^toolbox$")}, "message": "cannot rename back"}],
    })
    op = a.edit("toolbox", lambda s: with_(s, workdir="/srv"))
    assert op["state"] == "failed"
    assert op["error"] == "driver failed programming external connectivity on endpoint toolbox: Bind for 0.0.0.0:8080 failed: port is already allocated; restoring the old container failed: cannot rename back"
    # it still started the old one (its name is the temporary one)
    assert len([r for r in a.calls("POST", "/containers/bed3af") if r["path"].endswith("/start")]) == 1


def test_a_failure_to_remove_the_old_container_after_the_new_one_runs_names_the_leftover(start: Callable[..., Ctx]) -> None:
    a = start(engine={"fail_requests": [{"method": "DELETE", "path": re.compile(r"/containers/bed3af"), "message": "device or resource busy"}]})
    op = a.edit("toolbox", lambda s: with_(s, workdir="/srv"))
    assert_matches(op, {"state": "failed", "error": "device or resource busy; the old container remains as toolbox-old-000001"})
    assert_matches(op["result"]["container"], {"name": "toolbox", "state": "running"})
    assert len([r for r in a.calls("POST", "/containers/") if r["path"].endswith("/start")]) == 1


def test_an_edit_that_adds_a_bind_mount_or_a_privileged_value_is_checked_one_that_keeps_the_containers_own_is_not(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})
    spec = a.get("/admin/containers/toolbox/spec").json()["spec"]
    # toolbox already has a bind mount, cap NET_ADMIN and no-new-privileges: sending them back is fine without the settings (an in-place edit)
    assert a.edit("toolbox", lambda s: with_(s, memoryBytes=67108864))["state"] == "done"
    # widening the existing read-only bind to read-write is a new bind mount
    res = a.put("/admin/containers/toolbox", {"spec": {**spec, "mounts": [{**m, "readOnly": False} if m["type"] == "bind" else m for m in spec["mounts"]]}})
    assert [res.status_code, res.json()["error"]] == [400, "bind mounts are not allowed (see the bindMounts setting)"]
    res = a.put("/admin/containers/toolbox", {"spec": {**spec, "mounts": [*spec["mounts"], {"type": "bind", "source": "/etc", "destination": "/host"}]}})
    assert res.status_code == 400
    res = a.put("/admin/containers/toolbox", {"spec": {**spec, "capAdd": ["NET_ADMIN", "SYS_ADMIN"]}})
    assert [res.status_code, res.json()["error"]] == [400, "capAdd needs the allowPrivileged setting"]
    res = a.put("/admin/containers/toolbox", {"spec": {**spec, "privileged": True}})
    assert [res.status_code, res.json()["error"]] == [400, "privileged needs the allowPrivileged setting"]
    res = a.put("/admin/containers/toolbox", {"spec": {**spec, "securityOpt": ["no-new-privileges", "seccomp=unconfined"]}})
    assert res.json()["error"] == "securityOpt needs the allowPrivileged setting"
    res = a.put("/admin/containers/toolbox", {"spec": {**spec, "devices": [{"host": "/dev/x"}]}})
    assert res.json()["error"] == "devices needs the allowPrivileged setting"
    res = a.put("/admin/containers/toolbox", {"spec": with_(spec, networkMode="host", networks=None)})
    assert res.json()["error"] == "networkMode needs the allowPrivileged setting"


def test_a_privileged_container_stays_privileged_when_its_spec_is_sent_back_unchanged(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": True})
    assert a.create({"name": "priv", "image": "nginx:1.27", "privileged": True, "networkMode": "host", "pidMode": "host"})["state"] == "done"
    a.h.settings.allow_privileged = False
    spec = a.spec_of("priv")
    assert_matches(spec, {"privileged": True, "networkMode": "host", "pidMode": "host"})
    # in place, still allowed; a recreate is not (it has powers over the host)
    op = a.edit("priv", lambda s: with_(s, memoryBytes=67108864))
    assert op["state"] == "done", op.get("error")
    res = a.put("/admin/containers/priv", {"spec": {**spec, "env": ["A=1"]}})
    assert [res.status_code, res.json()["error"]] == [400, "env needs the allowPrivileged setting"]
    assert len(a.calls("POST", "/containers/create")) == 1
    # adding another one is refused
    res = a.put("/admin/containers/priv", {"spec": {**spec, "ipcMode": "host"}})
    assert res.json()["error"] == "ipcMode needs the allowPrivileged setting"


def test_edit_hidden_is_404_protected_and_stack_containers_are_409_with_the_reason_an_unknown_one_is_404(start: Callable[..., Ctx]) -> None:
    a = start(settings={"hide": ["internal-*"], "protect": ["postgres*"]})

    def body(image: str) -> dict[str, Any]:
        return {"spec": {"image": image}}

    res = a.put("/admin/containers/internal-agent", body("qodalis/agent:1"))
    assert [res.status_code, res.json()["error"]] == [404, "no such container: internal-agent"]
    res = a.put("/admin/containers/postgres-prod", body("postgres:17"))
    assert [res.status_code, res.json()["error"]] == [409, "container postgres-prod is protected"]
    res = a.put("/admin/containers/web", body("nginx:1.27"))
    assert [res.status_code, res.json()["error"]] == [409, "container web belongs to stack shop; change the stack's compose file"]
    res = a.put("/admin/containers/aa11bb", body("nginx:1.27"))
    assert [res.status_code, res.json()["error"]] == [400, "more than one container matches aa11bb"]
    assert a.put("/admin/containers/nope", body("nginx:1.27")).status_code == 404
    res = a.put("/admin/containers/toolbox", {"spec": {"image": "alpine:3.20", "cpus": 5000}})
    assert [res.status_code, res.json()["error"]] == [400, "cpus must be 0 (no limit) or a number from 0.01 to 1024"]


def test_a_new_name_that_a_pattern_would_hide_or_protect_or_that_exists_is_409(start: Callable[..., Ctx]) -> None:
    a = start(settings={"hide": ["internal-*"]})
    spec = a.get("/admin/containers/toolbox/spec").json()["spec"]
    res = a.put("/admin/containers/toolbox", {"spec": {**spec, "name": "internal-box"}})
    assert [res.status_code, res.json()["error"]] == [409, "container internal-box would be hidden or protected"]
    res = a.put("/admin/containers/toolbox", {"spec": {**spec, "name": "web"}})
    assert [res.status_code, res.json()["error"]] == [409, "a container named web already exists"]
    # its own name is not a conflict
    assert a.put("/admin/containers/toolbox", {"spec": spec}).status_code == 202


def test_a_spec_without_a_name_keeps_the_containers_name(start: Callable[..., Ctx]) -> None:
    a = start()
    op = a.edit("toolbox", lambda s: with_({k: v for k, v in s.items() if k != "name"}, workdir="/srv"))
    assert op["result"]["container"]["name"] == "toolbox"
    assert a.calls("POST", "/containers/create")[0]["query"] == {"name": "toolbox-next-000001"}


# -- read-only mode, sign-in and permissions -----------------------------------------------------------------------------


def test_read_only_create_and_edit_are_403_the_spec_read_still_works(start: Callable[..., Ctx]) -> None:
    a = start(settings={"read_only": True})
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27"}}).json() == {"error": "the Docker plugin is read-only"}
    assert a.put("/admin/containers/toolbox", {"spec": {"image": "alpine:3.20"}}).status_code == 403
    assert a.get("/admin/containers/toolbox/spec").status_code == 200
    assert [r for r in a.h.engine.requests if r["method"] != "GET"] == []


def test_without_sign_in_every_route_of_this_section_is_403(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_unprotected": False})
    text = "the Docker plugin needs a protected server (sign-in); see its allowUnprotected setting"
    assert a.get("/admin/containers/toolbox/spec").json() == {"error": text}
    assert a.post("/admin/containers", {"spec": {"image": "a"}}).json() == {"error": text}
    assert a.put("/admin/containers/toolbox", {"spec": {"image": "a"}}).json() == {"error": text}


def test_all_three_routes_need_docker_admin_the_commands_too() -> None:
    h = start_docker(settings={"allow_privileged": True}, protect=protect)
    try:
        tokens = add_users(h.client, {
            "reader": ["commands:execute", "docker:read"], "manager": ["commands:execute", "docker:read", "docker:manage"], "exec": ["commands:execute", "docker:exec"],
            "admin": ["commands:execute", "docker:admin"],
        })

        def call(method: str, path: str, token: Optional[str], body: Any) -> Any:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            return h.client.request(method, f"{DOCKER}{path}", headers=headers, **({"json": body} if body is not None else {}))

        routes = [
            ("GET", "/admin/containers/toolbox/spec", None), ("POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "name": "perm"}}),
            ("PUT", "/admin/containers/toolbox", {"spec": {"image": "alpine:3.20"}}),
        ]
        for method, path, body in routes:
            assert call(method, path, None, body).status_code == 401
            for role in ("reader", "manager", "exec"):
                assert (method, path, role, call(method, path, tokens[role], body).status_code) == (method, path, role, 403)
            assert call(method, path, tokens["admin"], body).status_code in (200, 202), (method, path)
        perms = sub_permissions(h.cli, "docker")
        assert [perms["run"], perms["create"], perms["update"]] == [["docker:admin"], ["docker:admin"], ["docker:admin"]]
        denied = run_command(h.client, h.cli, "docker run nginx:1.27", tokens["manager"])
        assert denied.status == 403
    finally:
        h.close()


def test_get_compose_tells_the_form_what_is_allowed(start: Callable[..., Ctx]) -> None:
    a = start(settings={"bind_mounts": ["/srv//a/", "/data", "relative", ""], "allow_privileged": True})
    body = a.get("/compose").json()
    assert_matches(body, {"bindMounts": ["/srv/a", "/data"], "allowPrivileged": True, "available": True})
    a.h.settings.compose_roots = []
    assert a.get("/compose").json() == {"available": False, "roots": [], "error": "no composeRoots are set", "bindMounts": ["/srv/a", "/data"], "allowPrivileged": True}


# -- audit ---------------------------------------------------------------------------------------------------------------


def audit_events(h: Any) -> list[list[Any]]:
    return [[e["event"], e["target"], e["properties"].get("error"), e["properties"].get("recreated")] for e in h.audit]


def test_audit_a_create_is_recorded_without_the_spec_and_its_env(start: Callable[..., Ctx]) -> None:
    a = start()
    a.create({"name": "demo", "image": "nginx:1.27", "env": ["DB_PASSWORD=hunter2"]})
    assert len(a.h.audit) == 1
    assert_matches(a.h.audit[0], {
        "event": "docker.container.create", "target": "docker:local/container/demo", "username": "anonymous", "details": "create container demo",
        "properties": {"host": "local", "image": "nginx:1.27", "recreated": False},
    })
    assert "hunter2" not in repr(a.h.audit)
    assert sorted(a.h.audit[0]["properties"]) == ["host", "image", "recreated"]


def test_audit_an_unnamed_container_is_recorded_under_the_name_the_engine_gave_it_a_failed_create_carries_the_error(start: Callable[..., Ctx]) -> None:
    a = start(engine={"fail_created_start": True})
    a.create({"image": "nginx:1.27"})
    events = audit_events(a.h)
    assert len(events) == 1
    assert events[0][:2] == ["docker.container.create", "docker:local/container/fake_1"]
    assert "port is already allocated" in events[0][2]
    assert events[0][3] is False
    assert re.search(r"^create container nginx:1.27 \(failed: ", a.h.audit[0]["details"])


def test_audit_edits_are_recorded_with_recreated_true_or_false(start: Callable[..., Ctx]) -> None:
    a = start()
    a.edit("toolbox", lambda s: with_(s, restartPolicy="always", maxRetries=None))
    a.edit("toolbox", lambda s: with_(s, workdir="/srv"))
    assert audit_events(a.h) == [["docker.container.update", "docker:local/container/toolbox", None, False], ["docker.container.update", "docker:local/container/toolbox", None, True]]
    assert a.h.audit[1]["properties"] == {"host": "local", "image": "alpine:3.20", "recreated": True}
    assert "very-secret" not in repr(a.h.audit)


def test_audit_refusals_are_recorded_with_the_error(start: Callable[..., Ctx]) -> None:
    a = start(settings={"read_only": True, "allow_privileged": False})
    a.post("/admin/containers", {"spec": {"name": "x", "image": "a"}})
    a.put("/admin/containers/toolbox", {"spec": {"image": "a"}})
    assert audit_events(a.h) == [
        ["docker.container.create", "docker:local/container/x", "the Docker plugin is read-only", None],
        ["docker.container.update", "docker:local/container/toolbox", "the Docker plugin is read-only", None],
    ]
    b = start(settings={"protect": ["postgres*"], "allow_privileged": False})
    b.put("/admin/containers/postgres-prod", {"spec": {"image": "postgres:17"}})
    b.put("/admin/containers/web", {"spec": {"image": "nginx:1.27"}})
    b.post("/admin/containers", {"spec": {"name": "a", "image": "nginx:1.27", "privileged": True}})
    b.post("/admin/containers", {"spec": {"name": "postgres-x", "image": "postgres:17"}})
    assert [e[:3] for e in audit_events(b.h)] == [
        ["docker.container.update", "docker:local/container/postgres-prod", "container postgres-prod is protected"],
        ["docker.container.update", "docker:local/container/web", "container web belongs to stack shop; change the stack's compose file"],
        ["docker.container.create", "docker:local/container/a", "privileged needs the allowPrivileged setting"],
        ["docker.container.create", "docker:local/container/postgres-x", "container postgres-x would be hidden or protected"],
    ]


def test_audit_invalid_input_and_unknown_containers_are_not_recorded(start: Callable[..., Ctx]) -> None:
    a = start()
    a.post("/admin/containers", {"spec": {"image": "a", "colour": 1}})
    a.put("/admin/containers/nope", {"spec": {"image": "a"}})
    assert a.h.audit == []


# -- docker run / create / update ----------------------------------------------------------------------------------------


def run(h: Any, line: str) -> Any:
    return run_command(h.client, h.cli, line, output_version=2)


def last_value(res: Any) -> Any:
    return res.body["outputs"][-1].get("value")


def test_run_a_progress_block_then_created_name_short_id_state(start: Callable[..., Ctx]) -> None:
    h = start().h
    res = run(h, 'docker run --name demo -p 8081:80 -e MODE=test -v data:/data --restart unless-stopped -m 64m nginx:1.27 nginx -g "daemon off;"')
    assert res.exit_code == 0
    assert [o["type"] for o in res.body["outputs"]] == ["progress", "text"]
    assert res.body["outputs"][1]["style"] == "success"
    assert re.fullmatch(r"Created demo \([0-9a-f]{12}\), running", res.body["outputs"][1]["value"])
    body = h.engine.calls("POST", "/containers/create")[0]["body"]
    assert_matches(body, {
        "Image": "nginx:1.27", "Env": ["MODE=test"], "Cmd": ["nginx", "-g", "daemon off;"],
        "HostConfig": {"Memory": 67108864, "RestartPolicy": {"Name": "unless-stopped"}, "Mounts": [{"Type": "volume", "Source": "data", "Target": "/data"}]},
    })
    assert [e["event"] for e in h.audit] == ["docker.container.create"]


def test_create_does_not_start_run_pull_never_fails_when_the_image_is_missing_with_exit_code_1(start: Callable[..., Ctx]) -> None:
    h = start().h
    created = run(h, "docker create --name later nginx:1.27")
    assert re.search(r"^Created later \([0-9a-f]{12}\), created$", created.body["outputs"][1]["value"])
    assert [r for r in h.engine.calls("POST", "/containers/") if r["path"].endswith("/start")] == []
    failed = run(h, "docker run --pull never nginx:1.26")
    assert failed.exit_code == 1
    assert_matches(failed.body["outputs"][-1], {"style": "error", "value": "Error: image nginx:1.26 is not on host local"})


def test_a_failed_start_ends_with_error_and_says_the_container_exists(start: Callable[..., Ctx]) -> None:
    h = start(engine={"fail_created_start": True}).h
    res = run(h, "docker run --name boom nginx:1.27")
    assert res.exit_code == 1
    lines = [o.get("value", o.get("label")) for o in res.body["outputs"]]
    assert "Error: driver failed programming" in lines[-2]
    assert re.search(r"^The container boom \([0-9a-f]{12}\) exists, created\.$", lines[-1])


def test_run_errors(start: Callable[..., Ctx]) -> None:
    h = start().h

    def error(line: str, **settings: Any) -> list[Any]:
        for key, value in {"bind_mounts": [], "allow_privileged": False, "read_only": False, **settings}.items():
            setattr(h.settings, key, value)
        res = run(h, line)
        return [res.exit_code, last_value(res)]

    assert error("docker run") == [1, "Error: name an image: docker run [options] <image> [command...]"]
    assert error("docker create --bogus nginx") == [1, "Error: unknown option --bogus"]
    assert error("docker run --env-file x nginx") == [1, "Error: --env-file is not supported"]
    assert error("docker run -m 1000 nginx") == [1, "Error: memory must be at least 6 MB"]
    assert error("docker run -m big nginx") == [1, "Error: invalid size big (use b, k, m or g, for example 512m)"]
    assert error("docker run -p x nginx") == [1, "Error: invalid publish x"]
    assert error("docker run -v /etc:/h nginx:1.27") == [1, "Error: bind mounts are not allowed (see the bindMounts setting)"]
    assert error("docker run -v /etc:/h nginx:1.27", bind_mounts=["/srv"]) == [1, "Error: bind mount /etc is outside the allowed folders"]
    assert error("docker run --privileged nginx:1.27") == [1, "Error: privileged needs the allowPrivileged setting"]
    assert error("docker run --name web nginx:1.27") == [1, "Error: a container named web already exists"]
    assert error("docker run nginx:1.27", read_only=True) == [1, "Error: the Docker plugin is read-only"]
    assert error("docker --host nope run nginx:1.27") == [1, "Error: unknown Docker host: nope"]
    assert error("docker run --network host --network backnet nginx:1.27", allow_privileged=True) == [1, "Error: networks cannot be set with network mode host"]
    assert h.engine.calls("POST", "/containers/create") == []


def test_update_an_in_place_edit_of_the_listed_options(start: Callable[..., Ctx]) -> None:
    h = start().h
    res = run(h, "docker update --memory 512m --restart on-failure:5 --cpus 2 --pids-limit 50 toolbox")
    assert res.exit_code == 0
    assert re.search(r"^Updated toolbox \(bed3af926db9\), running$", last_value(res))
    assert h.engine.calls("POST", f"/containers/{OLD_TOOLBOX}/update")[0]["body"] == {
        "RestartPolicy": {"Name": "on-failure", "MaximumRetryCount": 5}, "Memory": 536870912, "NanoCpus": 2_000_000_000, "PidsLimit": 50,
    }

    def err(line: str) -> Any:
        return last_value(run(h, line))

    assert err("docker update --name x toolbox") == "Error: unknown option --name"
    assert err("docker update toolbox") == "Error: nothing to update: give at least one option (--restart, --memory, --cpus, ...)"
    assert err("docker update --memory 512m") == "Error: name a container: docker update [options] <container>"
    assert err("docker update --memory 512m toolbox web") == "Error: docker update takes one container"
    assert "cannot be applied in place" in err("docker update --memory 0 toolbox")
    assert err("docker update --memory 512m web") == "Error: container web belongs to stack shop; change the stack's compose file"
    assert err("docker update --memory 512m nope") == "Error: no such container: nope"
    assert err("docker update --memory 1000 toolbox") == "Error: memory must be at least 6 MB"
    assert h.engine.calls("POST", "/containers/create") == []


def test_v1_clients_see_the_same_lines_as_text(start: Callable[..., Ctx]) -> None:
    h = start().h
    res = run_command(h.client, h.cli, "docker run --name v1 nginx:1.27")
    assert res.exit_code == 0
    assert re.search(r"Created v1 \([0-9a-f]{12}\), running", res.plain)


def test_a_container_the_command_created_can_be_removed_again_and_its_operation_shows_in_the_list(start: Callable[..., Ctx]) -> None:
    a = start()
    run(a.h, "docker create --name gone nginx:1.27")
    assert run(a.h, "docker rm gone --yes").exit_code == 0
    assert len(a.h.engine.calls("DELETE", "/containers/")) == 1
    assert [o["kind"] for o in a.get("/operations").json()["operations"]] == ["container-create"]


# -- canonical specs -----------------------------------------------------------------------------------------------------


def test_two_ways_to_write_the_same_configuration_compare_equal_a_real_difference_is_named() -> None:
    a = validate_spec({"image": "nginx", "name": "x", "env": ["B=2", "A=1"], "ports": [{"private": 80, "public": 0, "type": "tcp", "ip": "0.0.0.0"}], "restartPolicy": "no", "capAdd": ["net_admin"]})
    b = validate_spec({"image": "nginx:latest", "name": "x", "env": ["A=1", "B=2"], "ports": [{"private": 80}], "capAdd": ["NET_ADMIN"], "networkMode": "bridge"})
    assert canonical_spec(a) == canonical_spec(b)
    assert changed_fields(a, b) == []
    assert changed_fields({**a, "memoryBytes": 10485760, "workdir": "/x"}, b) == ["memoryBytes", "workdir"]


def test_masking_and_resolving_are_inverse_for_the_secret_like_names() -> None:
    spec = validate_spec({"image": "a", "env": ["A=1", "DB_PASSWORD=x", "API_TOKEN=y"]})
    shown = mask_spec(spec)
    assert shown["env"] == ["A=1", "DB_PASSWORD=••••••", "API_TOKEN=••••••"]
    assert resolve_masked(shown, ["DB_PASSWORD=x", "API_TOKEN=y"]) == spec
    raises(lambda: resolve_masked(shown, ["DB_PASSWORD=x"]), "env API_TOKEN has no value to keep")


def test_spec_from_inspect_is_the_inverse_of_the_mapping_for_a_container_the_engine_made() -> None:
    inspect = {
        "Id": "a" * 64, "Name": "/x", "Config": {"Image": "nginx", "Hostname": "aaaaaaaaaaaa", "Env": ["PATH=/bin", "A=1"], "Cmd": ["nginx"], "Labels": {"com.docker.compose.project": "p", "team": "t"}},
        "HostConfig": {
            "NetworkMode": "default", "RestartPolicy": {"Name": "no"}, "MemorySwap": 0, "PidsLimit": None, "ShmSize": 67108864, "LogConfig": {"Type": "json-file", "Config": {}},
            "IpcMode": "private", "CgroupnsMode": "private",
        },
        "Mounts": [], "NetworkSettings": {"Networks": {"bridge": {}}},
    }
    assert spec_from_inspect(inspect, {"Cmd": ["nginx"], "Env": ["PATH=/bin"]}) == {"name": "x", "image": "nginx", "env": ["A=1"], "labels": {"team": "t"}}


# -- contract amendments -------------------------------------------------------------------------------------------------


def test_amendment_1_a_field_left_out_of_an_edit_means_the_images_or_engines_default(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": True})
    gone = {"command", "user", "workdir", "memoryBytes", "cpus", "restartPolicy", "maxRetries", "labels", "ports", "tty", "dns"}
    a.edit("toolbox", lambda s: {k: v for k, v in s.items() if k not in gone})
    body = a.calls("POST", "/containers/create")[0]["body"]
    # the image's command, user and workdir apply again: nothing is sent for them, and the old container's values are not carried over
    for key in ["Cmd", "User", "WorkingDir", "Tty"]:
        assert key not in body, key
    assert "Labels" not in body
    for key in ["Memory", "NanoCpus", "RestartPolicy", "PortBindings", "Dns"]:
        assert key not in body["HostConfig"], key
    # only what a spec cannot express is kept
    assert_matches(body["HostConfig"], {"OomKillDisable": True, "GroupAdd": ["audio"]})
    fresh = a.get("/admin/containers/toolbox/spec").json()
    assert "memoryBytes" not in fresh["spec"]
    assert "workdir" not in fresh["spec"]


def test_amendment_1_explicit_zero_values_equal_leaving_the_field_out() -> None:
    base = validate_spec({"image": "a", "name": "x", "memoryBytes": 10485760, "cpus": 1, "cpusetCpus": "0", "tty": True, "restartPolicy": "always", "env": ["A=1"]})
    omitted = validate_spec({"image": "a", "name": "x"})
    zeros = validate_spec({"image": "a", "name": "x", "memoryBytes": 0, "cpus": 0, "cpusetCpus": None, "tty": False, "restartPolicy": "no", "env": [], "dns": [], "labels": {}})
    assert canonical_spec(zeros) == canonical_spec(omitted)
    assert changed_fields(zeros, base) == changed_fields(omitted, base)
    assert changed_fields(omitted, base) == ["cpus", "cpusetCpus", "env", "memoryBytes", "restartPolicy", "tty"]


def test_amendment_1_a_limit_left_out_is_removed_the_container_is_recreated_without_it(start: Callable[..., Ctx]) -> None:
    a = start()
    op = a.edit("toolbox", lambda s: with_(s, memoryBytes=0, cpus=0, pidsLimit=None, cpuShares=None))
    assert op["message"] == "recreated toolbox"
    body = a.calls("POST", "/containers/create")[0]["body"]["HostConfig"]
    for key in ["Memory", "NanoCpus", "PidsLimit", "CpuShares"]:
        assert key not in body, key
    spec = a.get("/admin/containers/toolbox/spec").json()["spec"]
    for key in ["memoryBytes", "cpus", "pidsLimit", "cpuShares"]:
        assert key not in spec


def test_amendment_2_a_bind_mount_the_container_already_has_is_kept_without_the_bind_mounts_check(start: Callable[..., Ctx]) -> None:
    a = start(settings={"bind_mounts": ["/data"]})
    # toolbox has /srv/tools -> /srv/tools (read-only), outside the allowed folders: sending it back is fine
    assert a.edit("toolbox", lambda s: with_(s, env=[*s["env"], "X=1"]))["state"] == "done"
    spec = a.get("/admin/containers/toolbox/spec").json()["spec"]
    bind = next(m for m in spec["mounts"] if m["type"] == "bind")

    def with_bind(m: dict[str, Any]) -> dict[str, Any]:
        return {"spec": {**spec, "mounts": [*[x for x in spec["mounts"] if x is not bind], m]}}

    # the same destination from another source, a second destination of the same source, and a widened mount are new
    res = a.put("/admin/containers/toolbox", with_bind({**bind, "source": "/srv/other"}))
    assert [res.status_code, res.json()["error"]] == [400, "bind mount /srv/other is outside the allowed folders"]
    res = a.put("/admin/containers/toolbox", {"spec": {**spec, "mounts": [*spec["mounts"], {**bind, "destination": "/elsewhere"}]}})
    assert [res.status_code, res.json()["error"]] == [400, "bind mount /srv/tools is outside the allowed folders"]
    res = a.put("/admin/containers/toolbox", with_bind({**bind, "readOnly": False}))
    assert res.status_code == 400
    # a source inside an allowed folder is fine
    res = a.put("/admin/containers/toolbox", {"spec": {**spec, "mounts": [*spec["mounts"], {"type": "bind", "source": "/data/x", "destination": "/x"}]}})
    assert res.status_code == 202


def test_amendment_3_get_compose_always_answers_bind_mounts_and_allow_privileged(start: Callable[..., Ctx]) -> None:
    a = start(settings={"bind_mounts": ["/srv/a/"], "allow_privileged": True})
    policy = {"bindMounts": ["/srv/a"], "allowPrivileged": True}
    assert_matches(a.get("/compose").json(), {"available": True, **policy})
    assert a.get("/compose?host=other").status_code == 404
    a.h.settings.hosts = {"other": {"endpoint": a.h.engine.endpoint}}
    assert a.get("/compose?host=other").json() == {"available": False, "roots": [a.h.compose_root], "error": "compose is not enabled for host other", **policy}
    a.h.settings.compose_command = "/nonexistent/docker compose"
    assert_matches(a.get("/compose").json(), {"available": False, "error": "the docker compose CLI was not found on this server", **policy})
    a.h.settings.compose_roots = []
    a.h.settings.allow_privileged = False
    assert a.get("/compose").json() == {"available": False, "roots": [], "error": "no composeRoots are set", "bindMounts": ["/srv/a"], "allowPrivileged": False}


def test_amendment_4_health_check_durations_may_be_fractional_seconds_nanoseconds_rounded_down() -> None:
    def hc(interval: float, timeout: Optional[float] = None, start_period: Optional[float] = None) -> Any:
        check: dict[str, Any] = {"test": ["CMD-SHELL", "x"], "intervalSeconds": interval}
        if timeout is not None:
            check["timeoutSeconds"] = timeout
        if start_period is not None:
            check["startPeriodSeconds"] = start_period
        return map_spec(validate_spec({"image": "a", "healthcheck": check}))["config"]["Healthcheck"]

    assert_matches(hc(0.5, 1.25, 0.001), {"Interval": 500_000_000, "Timeout": 1_250_000_000, "StartPeriod": 1_000_000})
    assert_matches(hc(0.29), {"Interval": 290_000_000})
    assert_matches(hc(1.0000000019), {"Interval": 1_000_000_001})
    assert_matches(hc(0.0000000009), {"Interval": 0})
    assert_matches(hc(30), {"Interval": 30_000_000_000})


def test_amendment_4_a_fractional_health_check_is_accepted_by_create_and_read_back_in_seconds(start: Callable[..., Ctx]) -> None:
    a = start()
    op = a.create({"name": "hc", "image": "nginx:1.27", "healthcheck": {"test": ["CMD-SHELL", "true"], "intervalSeconds": 0.5, "timeoutSeconds": 2.5, "retries": 3}}, start=False)
    assert op["state"] == "done", op.get("error")
    assert a.spec_of("hc")["healthcheck"] == {"test": ["CMD-SHELL", "true"], "intervalSeconds": 0.5, "timeoutSeconds": 2.5, "retries": 3}


def test_the_masked_value_sent_back_keeps_the_value_on_edit_also_when_the_env_order_changes(start: Callable[..., Ctx]) -> None:
    a = start()
    a.edit("toolbox", lambda s: with_(s, env=["LOG_LEVEL=debug", "API_KEY=••••••"], workdir="/x"))
    assert a.calls("POST", "/containers/create")[0]["body"]["Env"] == ["LOG_LEVEL=debug", "API_KEY=very-secret"]


# -- rules found in review ---------------------------------------------------------------------------------------------------


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


def test_review_1_auto_remove_a_recreate_is_409_an_in_place_update_still_works_the_refusal_is_audited(start: Callable[..., Ctx]) -> None:
    a = start()
    a.create({"name": "tmp", "image": "alpine:3.20", "command": ["sleep", "60"], "autoRemove": True})
    spec = a.spec_of("tmp")
    assert spec["autoRemove"] is True
    frm = len(a.h.engine.requests)
    res = a.put("/admin/containers/tmp", {"spec": {**spec, "workdir": "/srv"}})
    assert [res.status_code, res.json()["error"]] == [409, "container tmp removes itself when stopped (autoRemove); it cannot be recreated"]
    # dropping autoRemove is a recreate too
    assert a.put("/admin/containers/tmp", {"spec": {**spec, "autoRemove": False}}).status_code == 409
    assert a.changes(frm) == []
    assert_matches(a.h.audit[-1], {"event": "docker.container.update", "target": "docker:local/container/tmp"})
    assert "autoRemove" in a.h.audit[-1]["properties"]["error"]
    op = a.edit("tmp", lambda s: with_(s, memoryBytes=67108864, restartPolicy="no"))
    assert_matches(op, {"state": "done", "message": "updated in place"})


def test_review_2_container_modes_are_resolved_through_the_visible_list_hidden_and_unknown_are_404_protected_409(start: Callable[..., Ctx]) -> None:
    a = start(settings={"hide": ["internal-*"], "protect": ["postgres*"]})
    for field in ("networkMode", "pidMode", "ipcMode"):
        def spec(target: str) -> dict[str, Any]:
            return {"spec": {"image": "nginx:1.27", field: f"container:{target}"}}
        res = a.post("/admin/containers", spec("internal-agent"))
        assert [field, res.status_code, res.json()["error"]] == [field, 404, "no such container: internal-agent"]
        assert [field, a.post("/admin/containers", spec("nope")).status_code] == [field, 404]
        res = a.post("/admin/containers", spec("postgres-prod"))
        assert [field, res.status_code, res.json()["error"]] == [field, 409, "container postgres-prod is protected"]
        assert [field, a.post("/admin/containers", spec("web")).status_code] == [field, 202]


def test_review_2_a_target_that_is_privileged_or_uses_a_host_namespace_needs_allow_privileged(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": True})
    a.create({"name": "priv", "image": "nginx:1.27", "privileged": True})
    for mode in ("networkMode", "pidMode", "ipcMode", "usernsMode", "cgroupnsMode"):
        a.create({"name": f"host-{mode}", "image": "nginx:1.27", mode: "host"})
    a.h.settings.allow_privileged = False
    for target in ("priv", "host-networkMode", "host-pidMode", "host-ipcMode", "host-usernsMode", "host-cgroupnsMode"):
        for field in ("networkMode", "pidMode", "ipcMode"):
            res = a.post("/admin/containers", {"spec": {"image": "nginx:1.27", field: f"container:{target}"}})
            assert [target, field, res.status_code, res.json()["error"]] == [target, field, 400, f"{field} needs the allowPrivileged setting"]
    cid = next(c["id"] for c in a.get("/containers").json()["containers"] if c["name"] == "priv")
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "pidMode": f"container:{cid[:8]}"}}).status_code == 400
    a.h.settings.allow_privileged = True
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "pidMode": "container:priv"}}).status_code == 202


def test_review_2_on_an_edit_a_container_mode_the_container_already_has_is_kept(start: Callable[..., Ctx]) -> None:
    a = start()
    a.create({"name": "sidecar", "image": "nginx:1.27", "networkMode": "container:web"})
    a.h.settings.protect = ["web"]
    assert a.edit("sidecar", lambda s: with_(s, workdir="/srv"))["state"] == "done"
    spec = a.spec_of("sidecar")
    assert a.put("/admin/containers/sidecar", {"spec": {**spec, "ipcMode": "container:web"}}).status_code == 409


def test_review_3_a_volume_used_by_a_hidden_container_is_404_by_a_protected_one_only_read_only(start: Callable[..., Ctx]) -> None:
    a = start(settings={"hide": ["internal-*"], "protect": ["postgres*"]})

    def mount(source: str, read_only: Optional[bool] = None) -> dict[str, Any]:
        return {"spec": {"image": "nginx:1.27", "mounts": [{"type": "volume", "source": source, "destination": "/d", **({} if read_only is None else {"readOnly": read_only})}]}}
    res = a.post("/admin/containers", mount("agent_data"))
    assert [res.status_code, res.json()["error"]] == [404, "no such volume: agent_data"]
    assert a.post("/admin/containers", mount("agent_data", True)).status_code == 404
    res = a.post("/admin/containers", mount("prod_pgdata"))
    assert [res.status_code, res.json()["error"]] == [409, "volume prod_pgdata belongs to protected container postgres-prod"]
    assert a.post("/admin/containers", mount("prod_pgdata", True)).status_code == 202
    assert a.post("/admin/containers", mount("fresh_volume")).status_code == 202
    # tmpfs, binds and anonymous volumes are not volume names
    assert a.create({"name": "anon", "image": "nginx:1.27", "mounts": [{"type": "volume", "destination": "/a"}]})["state"] == "done"


def test_review_3_an_edit_keeps_the_mounts_the_container_has_and_checks_new_ones(start: Callable[..., Ctx]) -> None:
    a = start(settings={"protect": ["postgres*"]})
    a.create({"name": "reader", "image": "nginx:1.27", "mounts": [{"type": "volume", "source": "prod_pgdata", "destination": "/d", "readOnly": True}]})
    assert a.edit("reader", lambda s: with_(s, workdir="/srv"))["state"] == "done"
    spec = a.spec_of("reader")
    res = a.put("/admin/containers/reader", {"spec": {**spec, "mounts": [{**spec["mounts"][0], "readOnly": False}]}})
    assert [res.status_code, res.json()["error"]] == [409, "volume prod_pgdata belongs to protected container postgres-prod"]
    res = a.put("/admin/containers/reader", {"spec": {**spec, "mounts": [*spec["mounts"], {"type": "volume", "source": "prod_pgdata", "destination": "/e"}]}})
    assert res.status_code == 409
    assert any(e["properties"].get("error") == "volume prod_pgdata belongs to protected container postgres-prod" for e in a.h.audit)


def test_review_4_a_container_that_already_has_gated_fields_changing_image_command_entrypoint_or_user_needs_the_setting(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})
    spec = a.spec_of("toolbox")
    tries = [("image", {"image": "alpine:3.19"}), ("command", {"command": ["sh"]}), ("entrypoint", {"entrypoint": ["cat"]}), ("user", {"user": "root"})]
    for field, change in tries:
        res = a.put("/admin/containers/toolbox", {"spec": {**spec, **change}})
        assert [field, res.status_code, res.json()["error"]] == [field, 400, f"{field} needs the allowPrivileged setting"]
    assert len([e for e in a.h.audit if "needs the allowPrivileged" in str(e["properties"].get("error"))]) == 4
    # every edit that recreates it needs the setting; an in-place one does not
    other = a.put("/admin/containers/toolbox", {"spec": {**spec, "env": [*spec["env"], "X=1"]}})
    assert [other.status_code, other.json()["error"]] == [400, "env needs the allowPrivileged setting"]
    assert a.edit("toolbox", lambda s: with_(s, memoryBytes=67108864))["state"] == "done"
    a.h.settings.allow_privileged = True
    assert a.edit("toolbox", lambda s: with_(s, user="root", command=["sh"]))["state"] == "done"


def test_review_9_a_container_that_has_powers_only_through_a_container_target_counts_the_same(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": True})
    a.create({"name": "hostbox", "image": "nginx:1.27", "pidMode": "host"})
    a.create({"name": "hop1", "image": "nginx:1.27", "pidMode": "container:hostbox"})
    a.create({"name": "hop2", "image": "nginx:1.27", "pidMode": "container:hop1"})
    a.h.settings.allow_privileged = False
    for name in ("hop1", "hop2"):
        spec = a.spec_of(name)
        res = a.put(f"/admin/containers/{name}", {"spec": {**spec, "workdir": "/srv"}})
        assert [name, res.status_code, res.json()["error"]] == [name, 400, "workdir needs the allowPrivileged setting"]
        assert a.put(f"/admin/containers/{name}", {"spec": {**spec, "memoryBytes": 67108864}}).status_code == 202


def test_review_8_container_chains_are_followed_5_steps_at_most(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": True})
    a.create({"name": "c0", "image": "nginx:1.27", "networkMode": "host"})
    for i in range(1, 7):
        a.create({"name": f"c{i}", "image": "nginx:1.27", "networkMode": f"container:c{i - 1}"})
    a.h.settings.allow_privileged = False

    def make(target: str) -> Any:
        return a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networkMode": f"container:{target}"}})
    for target in ("c0", "c1", "c3", "c4"):
        assert [target, make(target).json()["error"]] == [target, "networkMode needs the allowPrivileged setting"]
    # a chain longer than 5 steps counts as powerful as well
    assert make("c6").json()["error"] == "networkMode needs the allowPrivileged setting"
    a.h.settings.allow_privileged = True
    assert make("c3").status_code == 202


def test_review_3_a_network_named_host_or_the_host_networks_id_is_the_host_network(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})
    res = a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networks": [{"name": "host"}]}})
    assert [res.status_code, res.json()["error"]] == [400, "networkMode needs the allowPrivileged setting"]
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networkMode": "host"}}).status_code == 400
    spec = a.spec_of("toolbox")
    res = a.put("/admin/containers/toolbox", {"spec": with_(spec, networkMode=None, networks=[{"name": "host"}])})
    assert [res.status_code, res.json()["error"]] == [400, "networkMode needs the allowPrivileged setting"]
    res = a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networks": [{"name": "084047555d8af3660ca7a5c51374ba3d467cbeeb4c9745a8aa6a413ddeb20424"}]}})
    assert [res.status_code, res.json()["error"]] == [400, "networkMode needs the allowPrivileged setting"]
    a.h.settings.allow_privileged = True
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networks": [{"name": "host"}]}}).status_code == 202


_STOP_HANGS = {"hang": re.compile(r"/containers/[0-9a-f]+/stop$")}


def _wait_for_stop(a: Ctx) -> None:
    until(lambda: any(r["path"].endswith("/stop") for r in a.calls("POST", "/containers/")))


def test_review_7_an_edit_of_the_old_new_next_or_old_container_while_a_recreate_runs_is_409(start: Callable[..., Ctx]) -> None:
    a = start(engine=_STOP_HANGS)
    spec = a.spec_of("toolbox")
    assert a.put("/admin/containers/toolbox", {"spec": {**spec, "workdir": "/srv"}}).status_code == 202
    _wait_for_stop(a)
    for ref in ("toolbox", OLD_TOOLBOX):
        res = a.put(f"/admin/containers/{ref}", {"spec": {**spec, "workdir": "/other"}})
        assert [ref, res.status_code, res.json()["error"]] == [ref, 409, "container toolbox is being updated"]
    res = a.put("/admin/containers/toolbox-next-000001", {"spec": {"image": "nginx:1.27"}})
    assert [res.status_code, res.json()["error"]] == [409, "container toolbox-next-000001 is being updated"]
    assert_matches(a.h.audit[-1], {"event": "docker.container.update", "properties": {"error": "container toolbox-next-000001 is being updated"}})


def test_review_4_a_container_without_such_fields_is_not_affected(start: Callable[..., Ctx]) -> None:
    a = start()
    a.create({"name": "plain", "image": "nginx:1.27"})
    assert a.edit("plain", lambda s: with_(s, command=["nginx"], user="nobody"))["state"] == "done"


def test_review_5_a_create_refuses_a_masked_value_an_edit_still_keeps_the_value(start: Callable[..., Ctx]) -> None:
    a = start()
    res = a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "env": ["A=1", "DB_PASSWORD=••••••"]}})
    assert [res.status_code, res.json()["error"]] == [400, "env DB_PASSWORD has no value to keep"]
    assert len(a.calls("POST", "/containers/create")) == 0
    # a value that merely contains the mask is a value
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "env": ["A=x••••••"]}}).status_code == 202
    assert a.edit("toolbox", lambda s: with_(s, workdir="/srv"))["state"] == "done"


def test_review_6_the_spec_read_leaves_out_hostname_and_domainname_with_the_host_network_or_another_containers() -> None:
    def inspect(mode: str) -> dict[str, Any]:
        return {"Id": "a" * 64, "Name": "/x", "Config": {"Image": "nginx", "Hostname": "myhost", "Domainname": "d.io"}, "HostConfig": {"NetworkMode": mode}, "NetworkSettings": {"Networks": {}}}
    for mode in ("host", "container:web"):
        out = spec_from_inspect(inspect(mode), {})
        assert "hostname" not in out and "domainname" not in out
    for mode in ("bridge", "default", "shop_default", "none"):
        assert_matches(spec_from_inspect(inspect(mode), {}), {"hostname": "myhost", "domainname": "d.io"})


def test_review_7_while_an_update_runs_the_containers_it_works_on_are_409_actions_rm_exec_prune(start: Callable[..., Ctx]) -> None:
    # the stop of the old container never answers: the new -next- container exists and the old one is still named toolbox
    a = start(engine=_STOP_HANGS)
    spec = a.spec_of("toolbox")
    assert a.put("/admin/containers/toolbox", {"spec": {**spec, "workdir": "/srv"}}).status_code == 202
    _wait_for_stop(a)
    for name in ("toolbox", OLD_TOOLBOX, "toolbox-next-000001"):
        busy = {"error": f"container {'toolbox' if len(name) > 40 else name} is being updated"}
        assert [name, a.post(f"/containers/{name}/restart").json()] == [name, busy]
        assert a.post(f"/containers/{name}/stop").status_code == 409
        assert a.post(f"/exec/{name}", {"command": ["id"]}).status_code == 409
        assert a.delete(f"/admin/containers/{name}?force=true").status_code == 409
    # the engine's list shows the new container created: prune must not take it
    before = len(a.calls("DELETE", "/containers/"))
    pruned = a.post("/admin/containers/prune")
    assert "toolbox-next-000001" not in pruned.json()["removed"]
    assert len(a.calls("DELETE", "/containers/")) == before + len(pruned.json()["removed"])
    # an edit or create onto the same names is 409 as before
    assert a.post("/admin/containers", {"spec": {"name": "toolbox", "image": "nginx:1.27"}}).status_code == 409
    # other containers are not affected
    assert a.post("/containers/postgres-prod/restart").status_code == 200
    assert any(e["event"] == "docker.container.restart" and e["properties"].get("error") == "container toolbox is being updated" for e in a.h.audit)


def test_review_7_the_interactive_exec_checks_the_lock_too(start: Callable[..., Ctx]) -> None:
    a = start(engine=_STOP_HANGS)
    spec = a.spec_of("toolbox")
    assert a.put("/admin/containers/toolbox", {"spec": {**spec, "workdir": "/srv"}}).status_code == 202
    _wait_for_stop(a)
    service = a.h.plugin.service
    for call in (lambda: service.check_exec(None, "toolbox"), lambda: service.prepare_exec_session(None, "toolbox")):
        with pytest.raises(DockerError) as err:
            a.h.client.portal.call(call)
        assert (err.value.status, str(err.value)) == (409, "container toolbox is being updated")


def test_review_7_a_locked_name_is_released_when_the_operation_fails_too(start: Callable[..., Ctx]) -> None:
    a = start(engine={"fail_created_start": True})
    op = a.edit("toolbox", lambda s: with_(s, workdir="/srv"))
    assert op["state"] == "failed"
    assert a.post("/containers/toolbox/restart").status_code == 200
    assert len([r for r in a.calls("POST", "/containers/") if r["path"].endswith("/restart")]) == 1


def test_review_7_a_failure_while_reading_the_new_container_back_puts_the_old_one_back(start: Callable[..., Ctx]) -> None:
    new_id = _sha("created:1")
    a = start(engine={"fail_requests": [{"method": "GET", "path": re.compile(r"^/containers/json$"), "query": {"filters": re.compile(new_id[:8])}, "message": "engine hiccup"}]})
    op = a.edit("toolbox", lambda s: with_(s, workdir="/srv"))
    assert_matches(op, {"state": "failed", "error": "engine hiccup; the old container was restored"})
    assert_matches(op["result"]["container"], {"id": OLD_TOOLBOX, "name": "toolbox"})
    sequence = [c for c in a.changes() if "/create" not in c]
    assert re.match(r"^DELETE /containers/4a426a2e", sequence[-3])
    assert sequence[-2] == f"POST /containers/{OLD_TOOLBOX}/rename?name=toolbox"
    assert sequence[-1] == f"POST /containers/{OLD_TOOLBOX}/start"


def test_review_7_a_paused_container_is_paused_again_after_the_recreate(start: Callable[..., Ctx]) -> None:
    a = start()
    a.create({"name": "pz", "image": "nginx:1.27"})
    assert a.post("/containers/pz/pause").status_code == 200
    op = a.edit("pz", lambda s: with_(s, workdir="/srv"))
    assert op["state"] == "done", op.get("error")
    assert_matches(op["result"]["container"], {"name": "pz", "state": "paused"})
    sequence = [re.sub(r"[0-9a-f]{64}", "<id>", c) for c in a.changes() if re.search(r"unpause|stop|start|pause", c)]
    assert sequence[-4:] == ["POST /containers/<id>/unpause", "POST /containers/<id>/stop", "POST /containers/<id>/start", "POST /containers/<id>/pause"]


def test_review_7_the_restore_of_a_paused_container_pauses_it_again(start: Callable[..., Ctx]) -> None:
    # the second container the fake creates is the -next- one: its start fails
    next_id = _sha("created:2")
    a = start(engine={"fail_requests": [{"method": "POST", "path": re.compile(f"^/containers/{next_id}/start$"), "message": "cannot start"}]})
    a.create({"name": "pz", "image": "nginx:1.27"})
    assert a.post("/containers/pz/pause").status_code == 200
    op = a.edit("pz", lambda s: with_(s, workdir="/srv"))
    assert op["state"] == "failed"
    assert op["error"] == "cannot start; the old container was restored"
    sequence = [re.sub(r"[0-9a-f]{64}", "<id>", c) for c in a.changes()]
    assert sequence[-3:] == ["POST /containers/<id>/rename?name=pz", "POST /containers/<id>/start", "POST /containers/<id>/pause"]
    listed = a.get("/containers").json()["containers"]
    assert_matches(next(c for c in listed if c["name"] == "pz"), {"state": "paused"})


def test_review_8_durations_accept_gos_compound_form() -> None:
    assert [parse_duration(x) for x in ("1m30s", "1h2m", "2m500ms", "1.5s", "1h1m1s", "30s", "1m")] == [90, 3720, 120.5, 1.5, 3661, 30, 60]
    for bad in ("", "1m30", "m", "1 m", "1x", "1m 30s", "-1s"):
        with pytest.raises(Exception, match="invalid duration"):
            parse_duration(bad)
    parse_options(["--health-interval", "1m30s", "--health-cmd", "x", "img"], "run")
    assert_matches(
        parse_options(["--health-cmd", "x", "--health-interval", "1m30s", "--health-start-period", "2h", "img"], "run").spec["healthcheck"],
        {"intervalSeconds": 90, "startPeriodSeconds": 7200},
    )


# -- compose follows the same rules ---------------------------------------------------------------------------------------------


def cfg(services: dict[str, Any], **extra: Any) -> str:
    import json

    return f"services: {{}}\n# fake-config: {json.dumps({'name': 'newapp', 'services': services, **extra}, separators=(',', ':'), ensure_ascii=False)}\n"


def _write_compose(a: Ctx, content: str, name: str = "newapp") -> Any:
    return a.put(f"/admin/stacks/{name}/compose", {"content": content})


def test_compose_privileged_fields_are_refused_with_the_service_and_the_field_the_write_changes_nothing(start: Callable[..., Ctx]) -> None:
    import os

    a = start(settings={"allow_privileged": False})
    cases: list[tuple[str, dict[str, Any]]] = [
        ("privileged", {"privileged": True}), ("cap_add", {"cap_add": ["NET_ADMIN"]}), ("devices", {"devices": ["/dev/fuse:/dev/fuse:rwm"]}), ("security_opt", {"security_opt": ["seccomp=unconfined"]}),
        ("network_mode", {"network_mode": "host"}), ("pid", {"pid": "host"}), ("ipc", {"ipc": "host"}), ("userns_mode", {"userns_mode": "host"}), ("cgroup", {"cgroup": "host"}),
    ]
    for field, d in cases:
        res = _write_compose(a, cfg({"ok": {}, "web": d}))
        assert [field, res.status_code, res.json()["error"]] == [field, 400, f"service web: {field} needs the allowPrivileged setting"]
    assert not os.path.exists(os.path.join(a.h.compose_root, "newapp"))
    assert a.get("/stacks/newapp").status_code == 404
    a.h.settings.allow_privileged = True
    for _field, d in cases:
        assert _write_compose(a, cfg({"web": d})).status_code == 200


def test_compose_the_config_check_runs_after_config_quiet_on_the_temp_file_with_the_same_flags(start: Callable[..., Ctx]) -> None:
    import os

    a = start()
    assert _write_compose(a, "services:\n  web:\n    image: nginx\n").status_code == 200
    calls = [c for c in a.h.compose_calls() if "config" in c.args]
    # 1. config --quiet; 2. the one resolution of the file (paths kept); 3. that resolved again from a private copy, reading only what was checked
    assert [c.args[-2:] for c in calls] == [["config", "--quiet"], ["json", "--no-env-resolution"], ["--format", "json"]]
    assert next(x for x in calls[1].args if x.startswith("--file=")) == next(x for x in calls[0].args if x.startswith("--file="))
    assert calls[1].cwd == os.path.join(a.h.compose_root, "newapp")
    third = calls[2].args
    assert re.search(r"plugin-data/docker/tmp/c-[^/]+/stack\.json$", next(x for x in third if x.startswith("--file=")))
    assert f"--project-directory={os.path.join(a.h.compose_root, 'newapp')}" in third
    assert "--env-file=/dev/null" in third
    assert os.listdir(os.path.join(a.h.data_dir, "plugin-data", "docker", "tmp")) == []
    assert os.listdir(os.path.join(a.h.compose_root, "newapp")) == ["compose.yaml"]


def test_compose_a_refused_write_leaves_an_existing_file_as_it_was_and_no_temp_file(start: Callable[..., Ctx]) -> None:
    import os

    a = start(settings={"allow_privileged": False})
    file = os.path.join(a.h.compose_root, "analytics", "compose.yaml")
    before = open(file, encoding="utf-8").read()
    res = _write_compose(a, cfg({"web": {"privileged": True}}), "analytics")
    assert res.status_code == 400
    assert open(file, encoding="utf-8").read() == before
    assert os.listdir(os.path.join(a.h.compose_root, "analytics")) == ["compose.yaml"]
    assert_matches(a.h.audit[-1], {"event": "docker.stack.compose.write", "properties": {"error": "service web: privileged needs the allowPrivileged setting"}})


def test_compose_bind_sources_must_be_under_bind_mounts_or_the_stacks_own_folder(start: Callable[..., Ctx]) -> None:
    import os

    a = start(settings={"bind_mounts": ["/data/shared"]})
    root = a.h.compose_root

    def bind(source: str) -> str:
        return cfg({"web": {"volumes": [{"type": "bind", "source": source, "target": "/d"}]}})
    own = os.path.join(root, "newapp")
    os.makedirs(os.path.join(own, "data"), exist_ok=True)
    os.mkdir(os.path.join(root, "other"))
    os.symlink(os.path.join(root, "other"), os.path.join(own, "escape"))
    for ok in (f"{own}/data", "/data/shared", "/data/shared/x/../y"):
        assert [ok, _write_compose(a, bind(ok)).status_code] == [ok, 200]
    # the stack folder itself is never a source
    folder = _write_compose(a, bind(own))
    assert [folder.status_code, folder.json()["error"]] == [400, f"service web: bind mount {own} would expose the stack folder"]
    # outside the folders, a path under the stack folder that does not exist, and a link that leaves the folder
    for no in ("/etc", f"{root}/other/data", f"{own}/../other", "/data/sharedx", "/", f"{own}/missing", f"{own}/escape", f"{own}/escape/x"):
        res = _write_compose(a, bind(no))
        assert [no, res.status_code, res.json()["error"]] == [no, 400, f"service web: bind mount {no} is outside the allowed folders"]
    # a relative source is resolved by compose against the folder: the fake answers it absolute
    os.mkdir(os.path.join(own, "rel"))
    assert _write_compose(a, bind("@CWD@/rel")).status_code == 200
    # the folder of a stack that is not <root>/<name> is not a bind root: another name
    os.mkdir(os.path.join(root, "plain"))
    assert _write_compose(a, bind(os.path.join(root, "plain")), "other").status_code == 400


def test_compose_secrets_and_configs_with_a_file_follow_the_bind_rule(start: Callable[..., Ctx]) -> None:
    import os

    a = start(settings={"bind_mounts": ["/data/shared"]})
    own = os.path.join(a.h.compose_root, "newapp")
    os.makedirs(own, exist_ok=True)
    with open(os.path.join(own, "token.txt"), "w", encoding="utf-8") as f:
        f.write("x")

    def text(secrets: dict[str, Any], configs: Optional[dict[str, Any]] = None) -> str:
        return cfg({"web": {}}, secrets=secrets, configs=configs or {})
    for secrets in ({"t": {"file": f"{own}/token.txt"}}, {"t": {"environment": "TOKEN"}}):
        assert _write_compose(a, text(secrets)).status_code == 200
    assert _write_compose(a, text({}, {"c": {"content": "hello"}})).status_code == 200
    res = _write_compose(a, text({"t": {"file": "/etc/shadow"}}))
    assert [res.status_code, res.json()["error"]] == [400, "secret t: file /etc/shadow is outside the allowed folders"]
    res = _write_compose(a, text({}, {"c": {"file": "/etc/passwd"}}))
    assert [res.status_code, res.json()["error"]] == [400, "config c: file /etc/passwd is outside the allowed folders"]
    assert _write_compose(a, text({"t": {"file": f"{own}/missing"}})).status_code == 400


def test_compose_a_top_level_volume_with_driver_opts_or_a_driver_other_than_local_needs_allow_privileged(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})

    def vol(d: dict[str, Any]) -> str:
        return cfg({"web": {}}, volumes={"data": d})
    assert _write_compose(a, vol({"driver": "local"})).status_code == 200
    for d in ({"driver_opts": {"type": "nfs", "device": ":/x"}}, {"driver": "local", "driver_opts": {"o": "bind", "device": "/etc", "type": "none"}}, {"driver": "rexray"}):
        res = _write_compose(a, vol(d))
        assert [res.status_code, res.json()["error"]] == [400, "volume data: driver options need the allowPrivileged setting"]
    a.h.settings.allow_privileged = True
    assert _write_compose(a, vol({"driver_opts": {"o": "bind"}})).status_code == 200


def test_compose_a_network_named_host_or_the_host_networks_id_is_network_mode_host(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})
    host_id = "084047555d8af3660ca7a5c51374ba3d467cbeeb4c9745a8aa6a413ddeb20424"
    for services, networks in (
        ({"web": {"networks": {"host": None}}}, {"host": {"name": "host", "external": True}}),
        ({"web": {"networks": ["front"]}}, {"front": {"name": "host", "external": True}}),
        ({"web": {"networks": ["front"]}}, {"front": {"name": host_id, "external": True}}),
    ):
        res = _write_compose(a, cfg(services, networks=networks))
        assert [res.status_code, res.json()["error"]] == [400, "service web: network_mode needs the allowPrivileged setting"]
    assert _write_compose(a, cfg({"web": {"networks": ["front"]}}, networks={"front": {"name": "shop_default", "external": True}})).status_code == 200
    a.h.settings.allow_privileged = True
    assert _write_compose(a, cfg({"web": {"networks": ["front"]}}, networks={"front": {"name": "host", "external": True}})).status_code == 200


def test_compose_more_privileged_fields_device_cgroup_rules_uts_runtime_cgroup_parent_gpus_reserved_devices(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})
    cases: list[tuple[str, dict[str, Any]]] = [
        ("device_cgroup_rules", {"device_cgroup_rules": ["c 1:3 mr"]}), ("uts", {"uts": "host"}), ("runtime", {"runtime": "nvidia"}), ("cgroup_parent", {"cgroup_parent": "m-group"}),
        ("gpus", {"gpus": [{"driver": "nvidia", "count": 1}]}), ("deploy.resources.reservations.devices", {"deploy": {"resources": {"reservations": {"devices": [{"capabilities": ["gpu"]}]}}}}),
    ]
    for field, d in cases:
        res = _write_compose(a, cfg({"web": d}))
        assert [field, res.status_code, res.json()["error"]] == [field, 400, f"service web: {field} needs the allowPrivileged setting"]
    assert _write_compose(a, cfg({"web": {"ipc": "private", "deploy": {"resources": {"limits": {"memory": "1g"}}}}})).status_code == 200
    a.h.settings.allow_privileged = True
    for _field, d in cases:
        assert _write_compose(a, cfg({"web": d})).status_code == 200


def test_compose_build_contexts_under_the_stack_folder_ssh_secrets_entitlements_privileged_and_network_host_are_refused(start: Callable[..., Ctx]) -> None:
    import json
    import os

    a = start()
    own = os.path.join(a.h.compose_root, "newapp")
    os.makedirs(os.path.join(own, "app"), exist_ok=True)
    for dockerfile in (os.path.join(own, "Dockerfile"), os.path.join(own, "app", "Dockerfile")):
        with open(dockerfile, "w", encoding="utf-8") as f:
            f.write("FROM x")

    def build(d: dict[str, Any]) -> str:
        return cfg({"web": {"build": d}})
    for ok in ({"context": own}, {"context": f"{own}/app"}, {"context": own, "additional_contexts": {"base": f"{own}/app", "img": "docker-image://alpine", "other": "service:db"}}, {"context": own, "args": {"A": "1"}, "target": "prod", "cache_from": ["alpine:3.20", "type=registry,ref=example.com/cache"]}):
        res = _write_compose(a, build(ok))
        assert [json.dumps(ok), res.status_code, res.json().get("error")] == [json.dumps(ok), 200, None]
    for bad in ("/etc", f"{own}/missing", "https://example.com/repo.git", a.h.compose_root):
        res = _write_compose(a, build({"context": bad}))
        assert [bad, res.status_code, res.json()["error"]] == [bad, 400, f"service web: build context {bad} is outside the stack folder"]
    res = _write_compose(a, build({"context": own, "additional_contexts": {"x": "/etc"}}))
    assert res.json()["error"] == "service web: build context /etc is outside the stack folder"
    for field, d in (("ssh", {"ssh": ["default"]}), ("secrets", {"secrets": ["s"]}), ("entitlements", {"entitlements": ["network.host"]}), ("privileged", {"privileged": True}), ("network", {"network": "host"})):
        r = _write_compose(a, build({"context": own, **d}))
        assert [field, r.status_code, r.json()["error"]] == [field, 400, f"service web: build.{field} is not allowed"]
    # allowPrivileged does not lift these
    a.h.settings.allow_privileged = True
    assert _write_compose(a, build({"context": own, "ssh": ["default"]})).status_code == 400


def test_compose_volumes_from_is_refused_when_the_container_has_binds_outside_the_allowed_folders_or_gated_powers(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False, "bind_mounts": ["/srv/data"]})

    def frm(x: str) -> str:
        return cfg({"web": {"volumes_from": [f"container:{x}"]}})
    res = _write_compose(a, frm("toolbox"))
    assert [res.status_code, res.json()["error"]] == [400, "service web: volumes_from toolbox needs the allowPrivileged setting"]
    assert _write_compose(a, frm("web")).status_code == 400
    assert _write_compose(a, frm("db")).status_code == 200
    a.h.settings.allow_privileged = True
    assert _write_compose(a, frm("toolbox")).status_code == 200


def test_compose_replicas_are_checked_against_hide_and_protect(start: Callable[..., Ctx]) -> None:
    a = start(settings={"protect": ["newapp-web-3", "newapp-api-100"]})
    res = _write_compose(a, cfg({"web": {"scale": 3}}))
    assert [res.status_code, res.json()["error"]] == [409, "service web: container newapp-web-3 would be hidden or protected"]
    assert _write_compose(a, cfg({"web": {"deploy": {"replicas": 5}}})).status_code == 409
    assert _write_compose(a, cfg({"web": {"scale": 2}})).status_code == 200
    assert _write_compose(a, cfg({"web": {}})).status_code == 200
    res = _write_compose(a, cfg({"api": {"scale": 5000}}))
    assert [res.status_code, res.json()["error"]] == [409, "service api: container newapp-api-100 would be hidden or protected"]
    # a container_name wins over the replica names
    assert _write_compose(a, cfg({"web": {"scale": 3, "container_name": "single"}})).status_code == 200


def test_compose_volumes_hidden_is_404_protected_only_read_only_named_volumes_resolve_through_the_top_level_name(start: Callable[..., Ctx]) -> None:
    a = start(settings={"hide": ["internal-*"], "protect": ["postgres*"]})

    def vol(name: str, read_only: bool = False) -> str:
        return cfg({"web": {"volumes": [{"type": "volume", "source": "data", "target": "/d", **({"read_only": True} if read_only else {})}]}}, volumes={"data": {"name": name}})
    res = _write_compose(a, vol("agent_data"))
    assert [res.status_code, res.json()["error"]] == [404, "no such volume: agent_data"]
    res = _write_compose(a, vol("prod_pgdata"))
    assert [res.status_code, res.json()["error"]] == [409, "volume prod_pgdata belongs to protected container postgres-prod"]
    assert _write_compose(a, vol("prod_pgdata", True)).status_code == 200
    assert _write_compose(a, vol("newapp_data")).status_code == 200
    # without a top-level name the volume is <project>_<name>
    plain = cfg({"web": {"volumes": [{"type": "volume", "source": "prod_pgdata", "target": "/d"}]}})
    assert _write_compose(a, plain).status_code == 200


def test_compose_container_name_and_labels_follow_hide_and_protect_a_default_name_too(start: Callable[..., Ctx]) -> None:
    a = start(settings={"hide": ["label:qodalis.hidden"], "protect": ["postgres*", "newapp-locked-*"]})
    res = _write_compose(a, cfg({"web": {"container_name": "postgres-2"}}))
    assert [res.status_code, res.json()["error"]] == [409, "service web: container postgres-2 would be hidden or protected"]
    res = _write_compose(a, cfg({"web": {"labels": {"qodalis.hidden": "true"}}}))
    assert [res.status_code, res.json()["error"]] == [409, "service web: container newapp-web-1 would be hidden or protected"]
    res = _write_compose(a, cfg({"locked": {}}))
    assert [res.status_code, res.json()["error"]] == [409, "service locked: container newapp-locked-1 would be hidden or protected"]
    assert _write_compose(a, cfg({"web": {"container_name": "fine", "labels": {"a": "b"}}})).status_code == 200


def test_compose_container_modes_and_volumes_from_are_resolved_like_references_service_modes_are_fine(start: Callable[..., Ctx]) -> None:
    a = start(settings={"hide": ["internal-*"], "protect": ["postgres*"]})
    for field in ("network_mode", "pid", "ipc"):
        res = _write_compose(a, cfg({"web": {field: "container:internal-agent"}}))
        assert [field, res.status_code] == [field, 404]
        res = _write_compose(a, cfg({"web": {field: "container:postgres-prod"}}))
        assert [field, res.status_code, res.json()["error"]] == [field, 409, "container postgres-prod is protected"]
        assert _write_compose(a, cfg({"web": {}, "side": {field: "service:web"}})).status_code == 200
        assert _write_compose(a, cfg({"web": {field: "container:web"}})).status_code == 200
    res = _write_compose(a, cfg({"web": {"volumes_from": ["container:postgres-prod:ro"]}}))
    assert [res.status_code, res.json()["error"]] == [409, "container postgres-prod is protected"]
    assert _write_compose(a, cfg({"web": {"volumes_from": ["container:internal-agent"]}})).status_code == 404
    assert _write_compose(a, cfg({"web": {"volumes_from": ["db", "container:web:rw"]}})).status_code == 200


def test_compose_up_checks_the_file_before_it_starts_a_refusal_is_the_answer_audited(start: Callable[..., Ctx]) -> None:
    import os

    a = start(settings={"allow_privileged": False})
    os.makedirs(os.path.join(a.h.compose_root, "priv"), exist_ok=True)
    with open(os.path.join(a.h.compose_root, "priv", "compose.yaml"), "w", encoding="utf-8") as f:
        f.write(cfg({"web": {"privileged": True}}))
    res = a.post("/admin/stacks/priv/up", {})
    assert [res.status_code, res.json()] == [400, {"error": "service web: privileged needs the allowPrivileged setting"}]
    assert a.get("/operations").json()["operations"] == []
    assert [c for c in a.h.compose_calls() if "up" in c.args] == []
    assert_matches(a.h.audit[-1], {"event": "docker.stack.up", "properties": {"error": "service web: privileged needs the allowPrivileged setting"}})
    # with the setting it deploys
    a.h.settings.allow_privileged = True
    ok = a.post("/admin/stacks/priv/up", {})
    assert ok.status_code == 202
    a.wait(ok.json()["operation"]["id"])


def test_compose_an_existing_stack_whose_file_breaks_a_rule_can_still_be_stopped_started_and_taken_down_not_deployed(start: Callable[..., Ctx]) -> None:
    import json
    import os

    a = start(settings={"allow_privileged": False})
    file = os.path.join(a.h.compose_root, "shop", "docker-compose.yml")
    with open(file, encoding="utf-8") as f:
        text = f.read()
    with open(file, "w", encoding="utf-8") as f:
        f.write(f"{text}# fake-config: {json.dumps({'name': 'shop', 'services': {'web': {'privileged': True}}}, separators=(',', ':'))}\n")
    assert a.post("/stacks/shop/stop").status_code == 200
    assert a.post("/stacks/shop/start").status_code == 200
    assert a.post("/stacks/shop/restart").status_code == 200
    up = a.post("/admin/stacks/shop/up", {})
    assert [up.status_code, up.json()["error"]] == [400, "service web: privileged needs the allowPrivileged setting"]
    down = a.post("/admin/stacks/shop/down", {})
    assert [down.status_code, down.json()["ok"]] == [200, True]


def test_compose_a_cli_that_answers_something_that_is_not_json_or_fails_is_400_and_nothing_is_written(start: Callable[..., Ctx], tmp_path: Any) -> None:
    import os
    import stat

    def script(name: str, body: str) -> str:
        path = os.path.join(str(tmp_path), name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        return path
    first = script("cli", '#!/bin/sh\ncase "$*" in *version*) echo v5.7.1;; *json*) echo "not json";; esac\nexit 0\n')
    a = start(settings={"compose_command": first})
    res = _write_compose(a, "services: {}\n")
    assert [res.status_code, res.json()["error"]] == [400, "compose config did not answer JSON"]
    assert not os.path.exists(os.path.join(a.h.compose_root, "newapp"))
    failing = script("cli2", '#!/bin/sh\ncase "$*" in *version*) echo v5.7.1;; *json*) echo "boom" >&2; exit 3;; esac\nexit 0\n')
    a.h.settings.compose_command = failing
    assert _write_compose(a, "services: {}\n").json() == {"error": "boom"}


# -- rules found in the third review ---------------------------------------------------------------------------------------------


def cfg3(services: dict[str, Any], extra: Optional[dict[str, Any]] = None, paths: Optional[dict[str, Any]] = None) -> str:
    import json

    text = f"services: {{}}\n# fake-config: {json.dumps({'name': 'newapp', 'services': services, **(extra or {})}, separators=(',', ':'), ensure_ascii=False)}\n"
    if paths is not None:
        text += f"# fake-paths: {json.dumps({'name': 'newapp', 'services': paths}, separators=(',', ':'), ensure_ascii=False)}\n"
    return text


def test_third_1_up_runs_the_checked_config_from_a_private_0600_file_outside_the_stack_folder(start: Callable[..., Ctx]) -> None:
    import json
    import os

    a = start()
    folder = os.path.join(a.h.compose_root, "priv")
    os.makedirs(folder, exist_ok=True)
    checked = {"name": "priv", "services": {"web": {"image": "nginx"}}}
    with open(os.path.join(folder, "compose.yaml"), "w", encoding="utf-8") as f:
        f.write(f"services: {{}}\n# fake-config: {json.dumps(checked, separators=(',', ':'))}\n")
    res = a.post("/admin/stacks/priv/up", {})
    assert res.status_code == 202
    a.wait(res.json()["operation"]["id"])
    up = next(c for c in a.h.compose_calls() if "up" in c.args)
    file = next(x for x in up.args if x.startswith("--file="))[len("--file="):]
    own = up.args[2:] if up.args and up.args[0] == "--host" else up.args
    assert [x for x in own if not x.startswith("--file=")] == ["--project-name=priv", f"--project-directory={folder}", "--env-file=/dev/null", "up", "-d", "--remove-orphans"]
    assert not file.startswith(a.h.compose_root)
    with open(os.path.join(a.h.compose_root, ".compose-calls.log"), encoding="utf-8") as f:
        log = f.read()
    assert "up-file-mode=-rw-------" in log
    # exactly what config printed (the fake prints the line), not the file on disk
    assert f"up-file-content={json.dumps(checked, separators=(',', ':'))}" in log
    assert not os.path.exists(file)
    assert not os.path.exists(os.path.dirname(file))


def test_third_1_a_refused_or_failed_up_leaves_no_private_file_behind(start: Callable[..., Ctx]) -> None:
    import os

    a = start(settings={"allow_privileged": False})
    for name, content in (("bad", cfg3({"web": {"privileged": True}})), ("fail-x", cfg3({"web": {}}))):
        os.makedirs(os.path.join(a.h.compose_root, name), exist_ok=True)
        with open(os.path.join(a.h.compose_root, name, "compose.yaml"), "w", encoding="utf-8") as f:
            f.write(content)
    # a refused up never runs compose up at all
    assert a.post("/admin/stacks/bad/up", {}).status_code == 400
    assert [c for c in a.h.compose_calls() if "up" in c.args] == []
    failing = a.post("/admin/stacks/fail-x/up", {})
    assert a.wait(failing.json()["operation"]["id"])["state"] == "failed"
    up = next(c for c in a.h.compose_calls() if "up" in c.args)
    file = next(x for x in up.args if x.startswith("--file="))[len("--file="):]
    assert not os.path.exists(os.path.dirname(file))


def test_third_2_top_level_only_the_allowed_keys_and_extensions(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})
    res = _write_compose(a, cfg3({"web": {}}, {"include": [{"path": "x.yml"}]}))
    assert [res.status_code, res.json()["error"]] == [400, "include is not supported"]
    assert _write_compose(a, cfg3({"web": {}}, {"models": {"m": {}}})).json()["error"] == "models is not supported"
    assert _write_compose(a, cfg3({"web": {}}, {"x-common": {"a": 1}})).status_code == 200
    a.h.settings.allow_privileged = True
    assert _write_compose(a, cfg3({"web": {}}, {"models": {"m": {}}})).status_code == 200


def test_third_2_service_keys_outside_the_list_need_allow_privileged_null_values_are_absent(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})
    keys: list[tuple[str, dict[str, Any]]] = [
        ("use_api_socket", {"use_api_socket": True}), ("provider", {"provider": {"type": "x"}}), ("models", {"models": {"m": {}}}), ("isolation", {"isolation": "hyperv"}),
        ("credential_spec", {"credential_spec": {"file": "x"}}), ("storage_opt", {"storage_opt": {"size": "1G"}}), ("oom_kill_disable", {"oom_kill_disable": True}), ("group_add", {"group_add": ["1"]}),
        ("uts", {"uts": "private"}), ("userns_mode", {"userns_mode": "x"}), ("future_key", {"future_key": 1}), ("privileged", {"privileged": True}),
        ("post_start", {"post_start": [{"command": "x", "privileged": True}]}), ("pre_stop", {"pre_stop": [{"command": "x", "privileged": True}]}),
        ("deploy.endpoint_mode", {"deploy": {"endpoint_mode": "dnsrr"}}), ("deploy.mode", {"deploy": {"mode": "replicated-job"}}),
        ("deploy.resources.reservations.devices", {"deploy": {"resources": {"reservations": {"devices": [{"capabilities": ["gpu"]}]}}}}),
    ]
    for key, d in keys:
        res = _write_compose(a, cfg3({"web": d}))
        assert [key, res.status_code, res.json()["error"]] == [key, 400, f"service web: {key} needs the allowPrivileged setting"]
    fine = {
        "image": "nginx", "command": None, "x-note": 1, "post_start": [{"command": "x", "privileged": False}],
        "deploy": {"mode": "global", "replicas": 2, "resources": {"limits": {"cpus": "1"}, "reservations": {"memory": "1g"}}, "restart_policy": {"condition": "any"}},
        "ipc": "shareable", "healthcheck": {"test": ["CMD", "true"]},
    }
    assert _write_compose(a, cfg3({"web": fine})).status_code == 200
    a.h.settings.allow_privileged = True
    for _key, d in keys[:12]:
        assert _write_compose(a, cfg3({"web": d})).status_code == 200


def test_third_2_build_keys_the_allowed_ones_only_registry_caches_are_fine(start: Callable[..., Ctx]) -> None:
    import os

    a = start()
    own = os.path.join(a.h.compose_root, "newapp")
    os.makedirs(own, exist_ok=True)
    with open(os.path.join(own, "Dockerfile"), "w", encoding="utf-8") as f:
        f.write("FROM x")

    def build(d: dict[str, Any]) -> str:
        return cfg3({"web": {"build": {"context": own, **d}}})
    for key in ("isolation", "ulimits", "cache_to_local"):
        d = {"cache_to": ["type=local,dest=/tmp/x"]} if key == "cache_to_local" else {key: {"nofile": 1} if key == "ulimits" else "x"}
        field = "cache_to" if key == "cache_to_local" else key
        res = _write_compose(a, build(d))
        assert [key, res.status_code, res.json()["error"]] == [key, 400, f"service web: build.{field} is not allowed"]
    assert _write_compose(a, build({"cache_from": ["type=local,src=/x"]})).json()["error"] == "service web: build.cache_from is not allowed"
    ok = {"cache_from": ["alpine:3.20", "type=registry,ref=r/x"], "cache_to": ["type=registry,ref=r/x"], "dockerfile_inline": "FROM x", "tags": ["a:b"], "platforms": ["linux/amd64"], "no_cache": True, "pull": True}
    assert _write_compose(a, build(ok)).status_code == 200
    a.h.settings.allow_privileged = True
    assert _write_compose(a, build({"isolation": "x"})).status_code == 400


def test_third_2_top_level_networks_bridge_and_plain_keys_are_fine_driver_options_need_allow_privileged(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})

    def nets(d: dict[str, Any]) -> str:
        return cfg3({"web": {}}, {"networks": {"n": d}})
    ok = {"driver": "bridge", "internal": True, "attachable": True, "labels": {"a": "b"}, "ipam": {"config": [{"subnet": "10.9.0.0/24", "gateway": "10.9.0.1"}]}}
    assert _write_compose(a, nets(ok)).status_code == 200
    for d in ({"driver": "macvlan"}, {"driver_opts": {"parent": "eth0"}}, {"driver": "bridge", "driver_opts": {"com.docker.network.bridge.name": "br9"}}):
        res = _write_compose(a, nets(d))
        assert [res.status_code, res.json()["error"]] == [400, "network n: driver options need the allowPrivileged setting"]
    for d in ({"ipam": {"driver": "custom"}}, {"ipam": {"config": [{"subnet": "10.9.0.0/24", "aux_addresses": {"h": "10.9.0.9"}}]}}):
        assert _write_compose(a, nets(d)).json()["error"] == "network n: ipam needs the allowPrivileged setting"
    assert _write_compose(a, nets({"x_unknown": True})).json()["error"] == "network n: x_unknown needs the allowPrivileged setting"
    a.h.settings.allow_privileged = True
    assert _write_compose(a, nets({"driver": "macvlan"})).status_code == 200


def test_third_3_env_file_label_file_and_build_dockerfile_must_resolve_under_the_stack_folder(start: Callable[..., Ctx]) -> None:
    import os

    a = start()
    root = a.h.compose_root
    own = os.path.join(root, "newapp")
    os.makedirs(os.path.join(own, "app"), exist_ok=True)
    for path, text in ((os.path.join(own, "app.env"), "A=1"), (os.path.join(own, "app", "Dockerfile"), "FROM x"), (os.path.join(root, "outside.env"), "S=1")):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    # fine: inside, a relative dockerfile (joined to the context), an optional file that is missing
    ok = {"web": {"env_file": [{"path": f"{own}/app.env"}, {"path": f"{own}/gone.env", "required": False}], "label_file": [f"{own}/app.env"], "build": {"context": f"{own}/app", "dockerfile": "Dockerfile"}}}
    assert _write_compose(a, cfg3(ok)).status_code == 200
    bad: list[tuple[str, dict[str, Any], str]] = [
        ("env_file", {"env_file": [{"path": f"{root}/outside.env"}]}, f"{root}/outside.env"),
        ("env_file", {"env_file": [f"{root}/outside.env"]}, f"{root}/outside.env"),
        ("env_file", {"env_file": [{"path": f"{own}/missing.env"}]}, f"{own}/missing.env"),
        ("label_file", {"label_file": [f"{root}/outside.env"]}, f"{root}/outside.env"),
        ("build.dockerfile", {"build": {"context": f"{own}/app", "dockerfile": "../../outside.env"}}, f"{root}/outside.env"),
        ("build.dockerfile", {"build": {"context": f"{own}/app", "dockerfile": "/etc/passwd"}}, "/etc/passwd"),
    ]
    for key, d, path in bad:
        res = _write_compose(a, cfg3({"web": d}))
        assert [key, res.status_code, res.json()["error"]] == [key, 400, f"service web: {key} {path} is outside the stack folder"]
    calls = [c for c in a.h.compose_calls() if "--no-env-resolution" in c.args]
    assert len(calls) > 0
    assert calls[0].args[-4:] == ["config", "--format", "json", "--no-env-resolution"]


def test_third_3_a_compose_older_than_2_24_is_409_newer_ones_pass(start: Callable[..., Ctx], tmp_path: Any) -> None:
    import os
    import stat

    path = os.path.join(str(tmp_path), "old")
    with open(path, "w", encoding="utf-8") as f:
        f.write('#!/bin/sh\ncase "$*" in *version*) echo 2.23.3;; *json*) echo "{}";; esac\nexit 0\n')
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    a = start(settings={"compose_command": path})
    res = _write_compose(a, "services: {}\n")
    assert [res.status_code, res.json()["error"]] == [409, "compose 2.23.3 is too old (2.24 or newer)"]
    assert not os.path.exists(os.path.join(a.h.compose_root, "newapp"))


def test_third_4_no_bind_of_a_stack_lies_inside_a_read_write_bind_of_it(start: Callable[..., Ctx]) -> None:
    import os

    a = start()
    own = os.path.join(a.h.compose_root, "newapp")
    os.makedirs(os.path.join(own, "data", "sub"), exist_ok=True)
    os.makedirs(os.path.join(own, "other"), exist_ok=True)

    def vol(source: str, read_only: bool = False) -> dict[str, Any]:
        return {"type": "bind", "source": source, "target": f"/m{len(source)}", **({"read_only": True} if read_only else {})}

    def stack(web: list[dict[str, Any]], db: Optional[list[dict[str, Any]]] = None) -> str:
        return cfg3({"web": {"volumes": web}, "db": {"volumes": db or []}})
    res = _write_compose(a, stack([vol(f"{own}/data")], [vol(f"{own}/data/sub")]))
    assert [res.status_code, res.json()["error"]] == [400, f"service db: bind mount {own}/data/sub lies inside the read-write bind {own}/data"]
    # the same service too, and the order does not matter
    assert _write_compose(a, stack([vol(f"{own}/data/sub"), vol(f"{own}/data")])).status_code == 400
    assert _write_compose(a, stack([vol(f"{own}/data", True)], [vol(f"{own}/data/sub")])).status_code == 200
    assert _write_compose(a, stack([vol(f"{own}/data")], [vol(f"{own}/data"), vol(f"{own}/other")])).status_code == 200


def test_third_4_within_one_container_spec_no_bind_lies_inside_a_read_write_bind(start: Callable[..., Ctx]) -> None:
    a = start(settings={"bind_mounts": ["/data"]})

    def mounts(*m: dict[str, Any]) -> dict[str, Any]:
        return {"spec": {"image": "nginx:1.27", "mounts": list(m)}}

    def bind(source: str, destination: str, read_only: bool = False) -> dict[str, Any]:
        return {"type": "bind", "source": source, "destination": destination, **({"readOnly": True} if read_only else {})}
    res = a.post("/admin/containers", mounts(bind("/data/a", "/a"), bind("/data/a/b", "/b")))
    assert [res.status_code, res.json()["error"]] == [400, "bind mount /data/a/b lies inside the read-write bind /data/a"]
    assert a.post("/admin/containers", mounts(bind("/data/a/b", "/b"), bind("/data/a/../a", "/a"))).status_code == 400
    assert a.post("/admin/containers", mounts(bind("/data/a", "/a", True), bind("/data/a/b", "/b"))).status_code == 202
    assert a.post("/admin/containers", mounts(bind("/data/a", "/a"), bind("/data/c", "/c"))).status_code == 202


def test_third_5_the_edit_rule_counts_what_a_spec_cannot_express_and_binds_outside_bind_mounts() -> None:
    from qodalis_cli_docker import has_bind_outside, has_gated_powers

    assert has_gated_powers({"HostConfig": {}}) is False
    for power in ({"DeviceCgroupRules": ["c 1:3 mr"]}, {"DeviceRequests": [{"Driver": "nvidia"}]}, {"UTSMode": "host"}, {"Runtime": "nvidia"}, {"CgroupParent": "g"}, {"GroupAdd": ["1"]}, {"CapAdd": ["X"]}, {"Privileged": True}):
        assert has_gated_powers({"HostConfig": power}) is True, power
    for none in ({"Runtime": "runc"}, {"Runtime": ""}, {"UTSMode": ""}, {"GroupAdd": []}, {"DeviceRequests": None}):
        assert has_gated_powers({"HostConfig": none}) is False, none
    with_bind = {"Mounts": [{"Type": "bind", "Source": "/etc"}, {"Type": "volume", "Name": "v"}]}
    assert has_bind_outside(with_bind, ["/data"]) is True
    assert has_bind_outside(with_bind, ["/etc"]) is False
    assert has_bind_outside({"Mounts": [{"Type": "volume", "Name": "v"}]}, []) is False


def test_third_5_a_container_with_a_bind_outside_bind_mounts_needs_allow_privileged_for_a_recreate(start: Callable[..., Ctx]) -> None:
    a = start(settings={"bind_mounts": ["/data"], "allow_privileged": False})
    assert a.create({"name": "binder", "image": "nginx:1.27", "mounts": [{"type": "bind", "source": "/data/x", "destination": "/x"}]})["state"] == "done"
    # while its bind is allowed a recreate is fine
    assert a.edit("binder", lambda s: with_(s, workdir="/srv"))["state"] == "done"
    a.h.settings.bind_mounts = []
    spec = a.spec_of("binder")
    res = a.put("/admin/containers/binder", {"spec": {**spec, "workdir": "/other"}})
    assert [res.status_code, res.json()["error"]] == [400, "workdir needs the allowPrivileged setting"]
    assert a.edit("binder", lambda s: with_(s, memoryBytes=67108864))["state"] == "done"
    a.h.settings.allow_privileged = True
    assert a.edit("binder", lambda s: with_(s, workdir="/other"))["state"] == "done"


def test_third_6_a_compose_error_in_a_400_is_cut_to_its_first_line_300_characters_at_most(start: Callable[..., Ctx], tmp_path: Any) -> None:
    import os
    import stat

    def script(name: str, body: str) -> str:
        path = os.path.join(str(tmp_path), name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        return path
    first = script("cli", f'#!/bin/sh\ncase "$*" in *version*) echo v5.7.1; exit 0;; esac\necho "{"x" * 500}" >&2\necho "second line with a secret" >&2\nexit 1\n')
    a = start(settings={"compose_command": first})
    res = _write_compose(a, "services: {}\n")
    assert res.status_code == 400
    assert res.json()["error"] == "x" * 300
    # the config --format json failure is cut the same way
    second = script("cli2", '#!/bin/sh\ncase "$*" in *version*) echo v5.7.1; exit 0;; *--quiet*) exit 0;; esac\necho "first" >&2\necho "second" >&2\nexit 1\n')
    a.h.settings.compose_command = second
    assert _write_compose(a, "services: {}\n").json()["error"] == "first"


# -- rules found in the fourth review ------------------------------------------------------------------------------------------


def _private_tmp(a: Ctx) -> str:
    import os

    return os.path.join(a.h.data_dir, "plugin-data", "docker", "tmp")


def test_fourth_1_label_file_is_merged_into_labels_and_the_dockerfile_read_into_dockerfile_inline(start: Callable[..., Ctx]) -> None:
    import json
    import os

    a = start()
    folder = os.path.join(a.h.compose_root, "inl")
    os.makedirs(os.path.join(folder, "app"), exist_ok=True)
    with open(os.path.join(folder, "labels.env"), "w", encoding="utf-8") as f:
        f.write("# comment\nfile.label=from-file\nboth=file\n")
    with open(os.path.join(folder, "app", "Dockerfile"), "w", encoding="utf-8") as f:
        f.write("FROM alpine\nRUN echo hi\n")
    raw = {"name": "inl", "services": {"web": {"image": "nginx", "labels": {"both": "explicit"}, "label_file": [f"{folder}/labels.env"], "build": {"context": f"{folder}/app", "dockerfile": "Dockerfile"}}}}
    with open(os.path.join(folder, "compose.yaml"), "w", encoding="utf-8") as f:
        f.write(f"services: {{}}\n# fake-config: {json.dumps(raw, separators=(',', ':'))}\n")
    res = a.post("/admin/stacks/inl/up", {})
    assert res.status_code == 202
    a.wait(res.json()["operation"]["id"])
    with open(os.path.join(a.h.compose_root, ".compose-calls.log"), encoding="utf-8") as f:
        content = re.search(r"up-file-content=(.*)", f.read())
    assert content is not None
    run = json.loads(content.group(1))
    assert run["services"]["web"]["labels"] == {"file.label": "from-file", "both": "explicit"}
    assert "label_file" not in run["services"]["web"]
    assert run["services"]["web"]["build"] == {"context": f"{folder}/app", "dockerfile_inline": "FROM alpine\nRUN echo hi\n"}
    # the checks ran on the resolved copy, not on the stack folder: one --no-env-resolution and one from the private file
    configs = [c for c in a.h.compose_calls() if "config" in c.args]
    assert ["--no-env-resolution" in c.args for c in configs] == [True, False]
    assert re.search(r"plugin-data/docker/tmp/c-[^/]+/stack\.json$", next(x for x in configs[1].args if x.startswith("--file=")))


def test_fourth_1_a_dockerfile_over_1_mb_or_not_a_file_is_400_a_missing_default_dockerfile_is_outside_the_stack_folder(start: Callable[..., Ctx]) -> None:
    import os

    a = start()
    own = os.path.join(a.h.compose_root, "newapp")
    os.makedirs(os.path.join(own, "app"), exist_ok=True)
    with open(os.path.join(own, "app", "Dockerfile"), "w", encoding="utf-8") as f:
        f.write("x" * (1024 * 1024 + 1))

    def build(d: dict[str, Any]) -> str:
        return cfg3({"web": {"build": d}})
    res = _write_compose(a, build({"context": f"{own}/app"}))
    assert [res.status_code, res.json()["error"]] == [400, f"service web: build.dockerfile {own}/app/Dockerfile is not a file of 1 MB or less"]
    os.mkdir(os.path.join(own, "noimg"))
    res = _write_compose(a, build({"context": f"{own}/noimg"}))
    assert [res.status_code, res.json()["error"]] == [400, f"service web: build.dockerfile {own}/noimg/Dockerfile is outside the stack folder"]
    # dockerfile_inline needs no file
    assert _write_compose(a, build({"context": f"{own}/noimg", "dockerfile_inline": "FROM x"})).status_code == 200
    assert len(a.h.compose_calls()) > 0


def test_fourth_2_a_build_context_or_a_secret_file_inside_a_read_write_bind_of_the_stack_is_400(start: Callable[..., Ctx]) -> None:
    import os

    a = start()
    own = os.path.join(a.h.compose_root, "newapp")
    os.makedirs(os.path.join(own, "data", "sub"), exist_ok=True)
    for path, text in ((os.path.join(own, "data", "sub", "Dockerfile"), "FROM x"), (os.path.join(own, "data", "token.txt"), "x")):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def bind(read_only: bool = False) -> dict[str, Any]:
        return {"type": "bind", "source": f"{own}/data", "target": "/d", **({"read_only": True} if read_only else {})}
    res = _write_compose(a, cfg3({"web": {"volumes": [bind()], "build": {"context": f"{own}/data/sub"}}}))
    assert [res.status_code, res.json()["error"]] == [400, f"service web: build context {own}/data/sub lies inside the read-write bind {own}/data"]
    res = _write_compose(a, cfg3({"web": {"volumes": [bind()], "build": {"context": own, "dockerfile_inline": "FROM x", "additional_contexts": {"x": f"{own}/data/sub"}}}}))
    assert res.json()["error"] == f"service web: build context {own}/data/sub lies inside the read-write bind {own}/data"
    res = _write_compose(a, cfg3({"web": {"volumes": [bind()]}}, {"secrets": {"t": {"file": f"{own}/data/token.txt"}}}))
    assert res.json()["error"] == f"secret t: file {own}/data/token.txt lies inside the read-write bind {own}/data"
    res = _write_compose(a, cfg3({"web": {"volumes": [bind()]}}, {"configs": {"c": {"file": f"{own}/data/token.txt"}}}))
    assert res.json()["error"] == f"config c: file {own}/data/token.txt lies inside the read-write bind {own}/data"
    # a read-only bind, or no bind, is fine
    assert _write_compose(a, cfg3({"web": {"volumes": [bind(True)]}}, {"secrets": {"t": {"file": f"{own}/data/token.txt"}}})).status_code == 200
    assert _write_compose(a, cfg3({"web": {"build": {"context": f"{own}/data/sub"}}})).status_code == 200


def test_fourth_3_logging_drivers_json_file_local_journald_none_are_free_any_other_needs_allow_privileged(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})
    for driver in ("json-file", "local", "journald", "none"):
        assert [driver, _write_compose(a, cfg3({"web": {"logging": {"driver": driver, "options": {"max-size": "1m"}}}})).status_code] == [driver, 200]
    res = _write_compose(a, cfg3({"web": {"logging": {"driver": "gelf"}}}))
    assert [res.status_code, res.json()["error"]] == [400, "service web: logging driver gelf needs the allowPrivileged setting"]
    res = a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "logDriver": "syslog"}})
    assert [res.status_code, res.json()["error"]] == [400, "logDriver syslog needs the allowPrivileged setting"]
    for driver in ("json-file", "local", "journald", "none"):
        assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "logDriver": driver, "logOptions": {"a": "b"}}}).status_code == 202
    a.h.settings.allow_privileged = True
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "logDriver": "syslog"}}).status_code == 202


def test_fourth_3_a_log_driver_the_container_already_has_is_kept_on_an_edit(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": True})
    a.create({"name": "logger", "image": "nginx:1.27", "logDriver": "syslog"})
    a.h.settings.allow_privileged = False
    # the existing syslog driver is a power now (the edit rule), so only in-place edits stay free
    assert a.edit("logger", lambda s: with_(s, memoryBytes=67108864))["state"] == "done"


def test_fourth_4_annotations_run_oci_and_io_containerd_need_allow_privileged(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})
    for key in ("run.oci.keep_original_groups", "io.containerd.cri.runtime-handler"):
        res = _write_compose(a, cfg3({"web": {"annotations": {key: "1"}}}))
        assert [key, res.status_code, res.json()["error"]] == [key, 400, f"service web: annotation {key} needs the allowPrivileged setting"]
    # the list form too
    assert _write_compose(a, cfg3({"web": {"annotations": ["run.oci.x=1"]}})).status_code == 400
    assert _write_compose(a, cfg3({"web": {"annotations": {"com.example.note": "x"}}})).status_code == 200
    a.h.settings.allow_privileged = True
    assert _write_compose(a, cfg3({"web": {"annotations": {"run.oci.x": "1"}}})).status_code == 200


def test_fourth_5_an_external_network_whose_engine_driver_is_not_bridge_or_overlay_needs_allow_privileged(start: Callable[..., Ctx]) -> None:
    a = start(settings={"allow_privileged": False})

    def ext(name: str) -> str:
        return cfg3({"web": {"networks": ["front"]}}, {"networks": {"front": {"name": name, "external": True}}})
    res = _write_compose(a, ext("lan"))
    assert [res.status_code, res.json()["error"]] == [400, "network lan: driver macvlan needs the allowPrivileged setting"]
    for fine in ("shop_default", "backnet", "not-created-yet"):
        assert [fine, _write_compose(a, ext(fine)).status_code] == [fine, 200]
    res = a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networks": [{"name": "lan"}]}})
    assert [res.status_code, res.json()["error"]] == [400, "network lan: driver macvlan needs the allowPrivileged setting"]
    # by its id too, and a network mode naming it
    lan_id = "c4e8a1d2f3b4950617283a4b5c6d7e8f9a0b1c2d3e4f5061728394a5b6c7d8e9"
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networks": [{"name": lan_id}]}}).status_code == 400
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networkMode": "lan"}}).status_code == 400
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networks": [{"name": "shop_default"}]}}).status_code == 202
    a.h.settings.allow_privileged = True
    assert a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "networks": [{"name": "lan"}]}}).status_code == 202
    assert _write_compose(a, ext("lan")).status_code == 200


def test_fourth_6_the_private_files_live_under_the_data_folder_tmp_0700_one_folder_per_check_or_up_removed_after(start: Callable[..., Ctx]) -> None:
    import os
    import stat

    a = start()
    root = _private_tmp(a)
    assert _write_compose(a, cfg3({"web": {"image": "nginx"}})).status_code == 200
    assert stat.S_IMODE(os.stat(root).st_mode) == 0o700
    assert os.listdir(root) == []
    os.makedirs(os.path.join(a.h.compose_root, "p6"), exist_ok=True)
    with open(os.path.join(a.h.compose_root, "p6", "compose.yaml"), "w", encoding="utf-8") as f:
        f.write(cfg3({"web": {}}))
    res = a.post("/admin/stacks/p6/up", {})
    assert res.status_code == 202
    a.wait(res.json()["operation"]["id"])
    assert os.listdir(root) == []
    up = next(c for c in a.h.compose_calls() if "up" in c.args)
    assert next(x for x in up.args if x.startswith("--file=")).startswith(f"--file={root}/c-")


def test_fourth_6_a_bind_mounts_entry_that_covers_the_server_data_folder_is_ignored_and_logged(start: Callable[..., Ctx], caplog: Any) -> None:
    import logging

    a = start(settings={"bind_mounts": ["/", "/data"]})
    service = a.h.plugin.service
    with caplog.at_level(logging.WARNING):
        assert service.bind_mounts() == ["/data"]
        service.bind_mounts()
    warnings = [r.getMessage() for r in caplog.records if "covers the server's data folder" in r.getMessage()]
    assert warnings == ["docker: the bindMounts entry / covers the server's data folder and is ignored"]
    res = a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "mounts": [{"type": "bind", "source": a.h.data_dir, "destination": "/x"}]}})
    assert [res.status_code, res.json()["error"]] == [400, f"bind mount {a.h.data_dir} is outside the allowed folders"]
    res = a.post("/admin/containers", {"spec": {"image": "nginx:1.27", "mounts": [{"type": "bind", "source": "/data/x", "destination": "/x"}]}})
    assert res.status_code == 202
    assert a.get("/compose").json()["bindMounts"] == ["/data"]


# -- safe reads and literal inlined text (fifth round) --------------------------------------------------------------------------


def _up_content(a: Ctx) -> dict[str, Any]:
    import json
    import os

    with open(os.path.join(a.h.compose_root, ".compose-calls.log"), encoding="utf-8") as f:
        found = re.search(r"up-file-content=(.*)", f.read())
    assert found is not None
    return json.loads(found.group(1))


def test_fifth_1_text_put_into_dockerfile_inline_and_labels_keeps_every_dollar_literal(start: Callable[..., Ctx]) -> None:
    import json
    import os

    a = start()
    folder = os.path.join(a.h.compose_root, "lit")
    os.makedirs(os.path.join(folder, "app"), exist_ok=True)
    with open(os.path.join(folder, "app", "Dockerfile"), "w", encoding="utf-8") as f:
        f.write("ARG V=3\nFROM alpine:${V}\nRUN echo $HOME\n")
    with open(os.path.join(folder, "labels.env"), "w", encoding="utf-8") as f:
        f.write("home=${HOME}\nprice=$5\n")
    raw = {"name": "lit", "services": {"web": {"image": "nginx", "labels": {"explicit": "$$kept"}, "label_file": [f"{folder}/labels.env"], "build": {"context": f"{folder}/app", "dockerfile": "Dockerfile"}}}}
    with open(os.path.join(folder, "compose.yaml"), "w", encoding="utf-8") as f:
        f.write(f"services: {{}}\n# fake-config: {json.dumps(raw, separators=(',', ':'))}\n")
    res = a.post("/admin/stacks/lit/up", {})
    assert res.status_code == 202
    a.wait(res.json()["operation"]["id"])
    run = _up_content(a)
    assert run["services"]["web"]["build"]["dockerfile_inline"] == "ARG V=3\nFROM alpine:$${V}\nRUN echo $$HOME\n"
    # the explicit label is what compose printed (already escaped); the file's values are doubled
    assert run["services"]["web"]["labels"] == {"home": "$${HOME}", "price": "$$5", "explicit": "$$kept"}


def test_fifth_2_files_are_read_safely_a_final_link_a_link_out_a_directory_and_a_big_file_are_refused(start: Callable[..., Ctx]) -> None:
    import os

    a = start()
    root = a.h.compose_root
    own = os.path.join(root, "newapp")
    os.makedirs(os.path.join(own, "app"), exist_ok=True)

    def write(path: str, text: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    write(os.path.join(own, "real.env"), "A=1")
    write(os.path.join(root, "secret.env"), "S=1")
    os.symlink(os.path.join(own, "real.env"), os.path.join(own, "inside-link.env"))
    os.symlink(os.path.join(root, "secret.env"), os.path.join(own, "out-link.env"))
    os.mkdir(os.path.join(own, "dir.env"))
    write(os.path.join(own, "big.env"), "x" * (1024 * 1024 + 1))

    def at(d: dict[str, Any]) -> str:
        return cfg3({"web": d})

    def outside(key: str, path: str) -> str:
        return f"service web: {key} {path} is outside the stack folder"
    for link in ("inside-link.env", "out-link.env"):
        res = _write_compose(a, at({"env_file": [{"path": f"{own}/{link}"}]}))
        assert [link, res.status_code, res.json()["error"]] == [link, 400, outside("env_file", f"{own}/{link}")]
    # a Dockerfile that is a link
    write(os.path.join(own, "app", "Real"), "FROM x")
    os.symlink(os.path.join(own, "app", "Real"), os.path.join(own, "app", "Dockerfile"))
    res = _write_compose(a, at({"build": {"context": f"{own}/app"}}))
    assert [res.status_code, res.json()["error"]] == [400, outside("build.dockerfile", f"{own}/app/Dockerfile")]
    res = _write_compose(a, at({"env_file": [{"path": f"{own}/dir.env"}]}))
    assert res.json()["error"] == f"service web: env_file {own}/dir.env is not a file of 1 MB or less"
    res = _write_compose(a, at({"env_file": [{"path": f"{own}/big.env"}]}))
    assert res.json()["error"] == f"service web: env_file {own}/big.env is not a file of 1 MB or less"
    assert _write_compose(a, at({"env_file": [{"path": f"{own}/real.env"}]})).status_code == 200


def test_fifth_3_env_files_are_copied_into_the_private_folder_and_env_file_points_at_the_copies(start: Callable[..., Ctx]) -> None:
    import json
    import os

    a = start()
    folder = os.path.join(a.h.compose_root, "envs")
    os.makedirs(folder, exist_ok=True)
    for name, text in (("a.env", "A=1\n"), ("b.env", "B=2\n")):
        with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
            f.write(text)
    raw = {"name": "envs", "services": {"web": {"image": "nginx", "env_file": [{"path": f"{folder}/a.env"}, {"path": f"{folder}/b.env", "required": True}, {"path": f"{folder}/gone.env", "required": False}]}}}
    with open(os.path.join(folder, "compose.yaml"), "w", encoding="utf-8") as f:
        f.write(f"services: {{}}\n# fake-config: {json.dumps(raw, separators=(',', ':'))}\n")
    res = a.post("/admin/stacks/envs/up", {})
    assert res.status_code == 202
    a.wait(res.json()["operation"]["id"])
    run = _up_content(a)
    paths = [e["path"] for e in run["services"]["web"]["env_file"]]
    assert len(paths) == 2
    for p in paths:
        assert p.startswith(f"{os.path.join(a.h.data_dir, 'plugin-data', 'docker', 'tmp')}/c-")
        assert not p.startswith(folder)
    assert run["services"]["web"]["env_file"][1]["required"] is True
    # the copies are gone afterwards
    assert os.listdir(os.path.join(a.h.data_dir, "plugin-data", "docker", "tmp")) == []


def test_fifth_4_without_a_data_folder_the_private_files_go_to_a_fresh_0700_folder_under_the_system_temp_folder(start: Callable[..., Ctx]) -> None:
    import os

    a = start(no_data_dir=True)
    folder = os.path.join(a.h.compose_root, "nodata")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "compose.yaml"), "w", encoding="utf-8") as f:
        f.write(cfg3({"web": {}}))
    res = a.post("/admin/stacks/nodata/up", {})
    assert res.status_code == 202
    a.wait(res.json()["operation"]["id"])
    up = next(c for c in a.h.compose_calls() if "up" in c.args)
    file = next(x for x in up.args if x.startswith("--file="))[len("--file="):]
    assert re.search(r"/qcli-docker-[^/]+$", os.path.dirname(file))
    assert not os.path.exists(os.path.dirname(file))

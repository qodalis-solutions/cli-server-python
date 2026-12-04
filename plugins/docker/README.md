# qodalis-cli-server-plugin-docker

Docker for the [Qodalis CLI Server (Python)](https://github.com/qodalis-solutions/cli-server-python): containers, images,
compose stacks, volumes and networks of one or more Docker hosts, through the Docker Engine API, from the Qodalis Console
(a Docker page), the web terminal (`docker`), MCP and a REST API, with an interactive exec session in the Console. The
design and the contract shared with the Node and .NET servers is
`web-cli/docs/superpowers/specs/2026-12-04-docker-plugin-design.md`.

```bash
pip install qodalis-cli-server-plugin-docker
```

The plugin is opt-in and has no default endpoint: the Docker socket is root-equivalent, so the server's owner says which
engine to use. Without an `endpoint` the plugin is **needs configuration** (it registers nothing).

## Use

```python
from qodalis_cli import create_cli_server
from qodalis_cli_docker import plugin as docker

result = create_cli_server(CliServerOptions(
    configure=lambda builder: builder.add_plugin(docker, {"endpoint": "unix:///var/run/docker.sock", "protect": ["postgres*"]}),
))
```

or without the plugin loader:

```python
from qodalis_cli_docker import CliDockerBuilder, DockerSettings

plugin = (
    CliDockerBuilder()
    .set_settings(lambda: DockerSettings(endpoint="unix:///var/run/docker.sock", protect=["postgres*"]))
    .set_audit(record)  # optional: an async function of the audit entry (a dict)
    .build()
)
result.mount_plugin(plugin)  # routes, commands, permissions, the Console page, the MCP tools and the exec socket
```

The demo server enables the plugin only when `QCLI_DOCKER_ENDPOINT` is set (its value is the endpoint); it is protected
(users plugin), so the plugin serves signed-in callers; `QCLI_DOCKER_ALLOW_UNPROTECTED=true` turns `allowUnprotected` on.

## Settings

Config provider `docker`, section `settings` (Console Config page, `config set docker.settings.<key> <value>`). They are
read on every call, so a change applies without a restart, except hosts and TLS files, which apply to new connections.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `endpoint` | string, required | none | The default host (named `local`): `unix:///var/run/docker.sock`, `tcp://host:2375`, `tcp://host:2376` (TLS when a certificate is set or the port is 2376), `https://host:2376` |
| `tlsCa`, `tlsCert`, `tlsKey` | string | none | Paths of PEM files for the default host |
| `tlsVerify` | boolean | true | Verify the engine's certificate |
| `hosts` | json | `{}` | More hosts: `{ "<name>": { "endpoint": "...", "tlsCa": "...", "tlsCert": "...", "tlsKey": "...", "tlsVerify": true } }`; names match `^[a-z0-9][a-z0-9-]{0,31}$`, `local` is reserved; invalid entries are dropped and logged |
| `readOnly` | boolean | false | Refuse every change (actions, pulls, exec, removals, prunes, creation) |
| `hide` | string[] | `[]` | Containers nobody sees (404, left out of lists, counts, stacks, events) |
| `protect` | string[] | `[]` | Containers that can be read but not changed (409 `container <name> is protected`) |
| `composeRoots` | string[] | `[]` | Folders whose compose files `GET /stacks/{name}` may show (absolute paths); empty: no compose file is ever read |
| `allowUnprotected` | boolean | false | Serve callers that are not signed in (a server without the users plugin's protection); off: see the first rule below |
| `timeoutSeconds` | number 1-120 | 15 | Timeout of one Engine API call (not of streams, pulls or exec) |

A pattern of `hide` / `protect` is a container name with `*` wildcards (`postgres*`, case-sensitive, matched against the
name without the leading `/`), or `label:<key>` / `label:<key>=<value>`. Every route takes `?host=<name>`, every command
`--host <name>`; an unknown name is 404 / `Error: unknown Docker host: <name>`.

## Permissions

| Permission | Allows |
|---|---|
| `docker:read` | See containers, images, stacks, volumes, networks, logs and stats |
| `docker:manage` | Start, stop and restart containers and stacks, pull images |
| `docker:exec` | Run commands inside containers (REST, terminal, MCP and the exec socket) |
| `docker:admin` | Remove containers and images, prune, create and remove volumes and networks, take stacks down |

On a protected server the route gate maps GET to the first permission and other methods to the second of each path:
`/api/v1/qcli/docker` `docker:read` / `docker:manage`, `/exec` `docker:exec`, `/admin` `docker:admin`. The exec socket needs
`docker:exec` (the plugin checks it itself); the root command `docker` needs `docker:read` and each sub-command adds its own.

## REST API (`/api/v1/qcli/docker`)

Errors are `{ "error": "<text>" }`: 400 invalid input or an ambiguous container reference, 403 `the Docker plugin is
read-only` or `the Docker plugin needs a protected server (sign-in); see its allowUnprotected setting`, 404 unknown host,
container, image, volume, network, stack or operation, 409 `container <name> is protected` or the engine's own conflict,
502 `cannot reach Docker at <host>: <message>`, 504 an exec that did not finish. A container reference is a full id, an id
prefix of at least 3 characters or a name.

| Route | Permission | Answer |
|---|---|---|
| `GET /hosts` | read | `{ hosts, readOnly }` (each host probed with a 3 s timeout) |
| `GET /info`, `/df` | read | engine info; disk usage with reclaimable sizes |
| `GET /events?since=&limit=` | read | `{ host, events }`, newest first |
| `GET /containers?all=&stack=`, `/containers/{id}` | read | containers sorted by name; one with its detail (command, masked environment, mounts, networks) |
| `GET /containers/{id}/logs?tail=&since=&timestamps=` | read | `{ host, lines }`, oldest first |
| `GET /stats?ids=` | read | CPU, memory, network, block I/O and pids (two samples per container) |
| `GET /images`, `/stacks`, `/stacks/{name}`, `/volumes[/{name}]`, `/networks[/{id}]` | read | lists and details (`composeFile` of a stack when the host is a unix socket) |
| `GET /operations`, `/operations/{id}` | read | the last 50 operations (pulls), newest first |
| `POST /containers/{id}/start\|stop\|restart\|kill\|pause\|unpause` | manage | `{ ok, container }` |
| `POST /images/pull` `{ image }` | manage | 202 `{ operation }`; the pull runs in the background |
| `POST /stacks/{name}/start\|stop\|restart` | manage | `{ ok, results }` per container (a protected one is reported, the rest run) |
| `POST /stacks/{name}/pull` | manage | 202 `{ operation }` |
| `POST /exec/{id}` `{ command, user?, workdir?, timeoutSeconds? }` | exec | `{ exitCode, stdout, stderr, truncated }` (1 MB per stream; 504 on timeout) |
| `DELETE /admin/containers/{id}?force=&volumes=`, `POST /admin/containers/prune` | admin | `{ ok }`; `{ removed, reclaimedBytes }` (hidden and protected containers are never pruned) |
| `DELETE /admin/images/{id}?force=`, `POST /admin/images/prune` `{ all? }` | admin | `{ ok, untagged, deleted }`; `{ removed, reclaimedBytes }` |
| `POST /admin/volumes`, `DELETE /admin/volumes/{name}?force=`, `POST /admin/volumes/prune` | admin | 201 `{ volume }`; `{ ok }`; `{ removed, reclaimedBytes }` |
| `POST /admin/networks`, `DELETE /admin/networks/{id}`, `POST /admin/networks/prune` | admin | 201 `{ network }`; `{ ok }` (a built-in network is 409); `{ removed }` |
| `POST /admin/stacks/{name}/down` | admin | stops and removes the containers, then the stack's networks; refused whole (409) with a protected container |

There is no "compose up" from a file: the Engine API has no compose. `stacks start` starts the stack's existing
containers and `stacks down` removes them; creating a stack stays with `docker compose` on the host.

A pull publishes `docker:operation` on the event bus (data: the operation, audience `docker:read`) on each state change
and at most once a second while its progress changes.

## Exec socket

`WS /ws/v1/qcli/docker/exec?host=&container=&cmd=&user=&cols=&rows=&ticket=` (also `/ws/qcli/docker/exec`): an
interactive session with a TTY. `cmd` defaults to `/bin/sh -c 'command -v bash >/dev/null 2>&1 && exec bash || exec sh'`.
The messages are those of `/ws/v1/qcli/shell`: the client sends `{ "type": "stdin", "data" }` and
`{ "type": "resize", "cols", "rows" }`; the server `{ "type": "ready", "shell", "os" }` (`shell` is a short label: `sh` for
the default shell, else the first word of `cmd`), `{ "type": "stdout", "data" }`, `{ "type": "exit", "code" }` and
`{ "type": "error", "message" }`. Closing the socket ends the exec. Hidden and protected containers, read-only mode, an
unknown host or container, a container that is not running and an unreachable engine are refused with ONE message
`{ "type": "error", "message" }` (the text of the matching REST error) and a normal close (1000), because a browser cannot
read the status of a refused upgrade. The server's own origin check applies (a foreign origin is closed with 4403 `origin
not allowed`); a protected server closes with 4401 `unauthorized` (no or a used ticket) or 4403 `forbidden` (no
`docker:exec`), like the shell socket. `docker exec -it <container> [command...]` in a web terminal that can run sessions
(`sessions: true` in the request) answers with a `session` block that points at this socket (the container, `cmd`, `user`);
`docker exec <container>` without a command does too.

## Terminal commands

Output v2 (typed tables, status tones, key-value panels, progress); `--host <name>` everywhere, `--json` where data is
printed (the route's answer indented by 2); destructive commands ask first (`--yes`, `-y`).

| Command | Permission | Notes |
|---|---|---|
| `docker` | read | the hosts, a summary of the default host, the sub-commands |
| `docker hosts` | read | name, endpoint, state, version, containers |
| `docker ps [--all] [--stack <name>]` | read | running containers unless `--all`; a row opens `docker inspect` |
| `docker inspect <container>` | read | panels: container, ports, mounts, networks, environment |
| `docker logs <container> [--tail <n>] [--since <10m\|2h\|ISO>] [--timestamps] [--follow]` | read | `--follow` streams until stopped (streaming terminals) |
| `docker stats [container] [--watch]` | read | `--watch` refreshes the table every 2 s |
| `docker start\|stop\|restart\|kill\|pause\|unpause <container...>` | manage | one line per container; exit 1 when any failed |
| `docker rm <container...> [--force] [--volumes] [--yes]` | admin | asks first |
| `docker exec [options] <container> [<command...>]` | exec | options `-i`, `-t`, `-it`, `--interactive`, `--tty`, `--user`/`-u`, `--workdir`/`-w`, `--timeout <s>`, `--host` go BEFORE the container (as in the docker CLI); everything after the container is the command, flags included, taken from the raw line and split like a shell line: `docker exec web ls -la /`, `docker exec -u root web sh -c "echo a; exit 3"`. Output: stdout, then stderr (warning); the command's exit code |
| `docker images`, `docker images prune [--all] [--yes]` | read; admin | |
| `docker pull <image>` | manage | progress until done |
| `docker rmi <image...> [--force] [--yes]` | admin | asks first |
| `docker stacks`, `stacks show <name>` | read | the compose file is shown when it can be read |
| `docker stacks start\|up\|stop\|restart\|pull <name>` | manage | |
| `docker stacks down <name> [--yes]` | admin | asks first |
| `docker volumes`, `volumes inspect <name>` | read | |
| `docker volumes create <name> [--driver <d>]`, `rm <name...> [--force] [--yes]`, `prune [--yes]` | admin | |
| `docker networks`, `networks inspect <name>` | read | |
| `docker networks create <name> [--driver <d>] [--internal] [--subnet <cidr>]`, `rm <name...> [--yes]`, `prune [--yes]` | admin | |
| `docker system info`, `system df`, `system events [--since <1h>] [--follow]` | read | |

## MCP tools

The commands are MCP tools like every command (with their permissions); besides them the provider `docker` offers
structured tools returning the REST shapes: `docker_list_containers`, `docker_inspect_container`, `docker_logs`,
`docker_stats`, `docker_list_images`, `docker_list_stacks`, `docker_system_info` (`docker:read`, read-only hint),
`docker_start`, `docker_stop`, `docker_restart` (`docker:manage`) and `docker_exec` (`docker:exec`, destructive hint).
The structured provider has no remove or prune tool.

## Rules that hold for routes, commands, the socket and MCP alike

- Sign-in: the Docker socket is root-equivalent, so unless `allowUnprotected` is on a call without a signed-in caller (a
  server that is not protected) is refused everywhere: routes 403 `the Docker plugin needs a protected server (sign-in);
  see its allowUnprotected setting`, commands the same text after `Error: `, MCP tools the same error, the exec socket
  closes 4401 `login required`. The check is one method of the service, `assert_caller`, called once per call.
- `readOnly` refuses every change, including exec. Hidden containers do not exist. Protected containers can be read but
  not changed (actions, rm, exec, prune, stack actions on them).
- Every change is recorded in the server's audit log when it has one: event `docker.<object>.<action>`
  (`docker.container.restart`, `docker.image.pull`, `docker.exec.run`, `docker.exec.session`, `docker.stack.down`,
  `docker.volumes.prune`, ...), `target` `docker:<host>/<kind>/<name>`, `properties` `{ host, ... }`; the command of an exec
  is recorded, its output is not; failures carry `properties.error`, and so do changes refused by read-only mode or
  protection (hidden containers do not exist, so they leave no entry).
- A protected container, running or not, refuses `stacks down` of its stack whole; with hidden containers in the stack,
  `stacks down` leaves them and the stack's networks alone. `networks prune` is done by the plugin (not the engine's
  prune): it removes the unused custom networks and leaves those a hidden or protected container is attached to.
- Hidden containers also stay out of events: an event of another type that names one in its attributes is dropped.
- The exec socket's `exit` message carries the exec's real exit code; the exec of a client that leaves while the session
  starts is ended.
- A stack's compose file (`GET /stacks/{name}`) is shown only when the host is a unix socket and the first file of the
  `com.docker.compose.project.config_files` label is an absolute `.yml`/`.yaml` path whose real path lies under the real
  path of a `composeRoots` folder, is a regular file and has at most 256 KB; anything else is `composeFile: null`. The label
  is written by whoever created the container, so it is never trusted.
- A timed-out one-off exec (`504`) may keep running in the container: the Engine API cannot kill an exec.
- Pulls: at most 5 run at once (`409 too many operations are running (5 at most)`); a pull whose connection drops or that
  receives nothing for 120 s fails. `GET /stats` takes at most 100 ids (`400 too many ids (100 at most)`) and samples at
  most 10 containers at a time. A log line longer than 16 KB is cut and ends with `…`.
- Error texts never contain file-system paths of TLS files: an unreadable one is `cannot read the TLS files of <host>`.
- Nothing the plugin answers contains TLS key paths, registry credentials or unmasked secret-like environment values
  (names containing password, passwd, secret, token, key, credential or auth show `••••••`).

## Console page

The page is the Console module `@qodalis/console-module-docker` (group Operations, `docker:read`, with an Overview card),
embedded into the wheel by `scripts/copy_console.py` and served at `/qcli/modules/docker`; `set_console_dir(False)` leaves
it out (as does a build without the module: the plugin works without the page).

## Engine client

The plugin talks to the Engine API with a small HTTP/1.1 client on `asyncio` streams (unix socket, TCP, TLS; chunked
streams and the connection upgrade of an exec), not with `aiodocker` or `httpx`: it has no dependency besides FastAPI, and
the streams it needs (logs, events, pulls, a hijacked exec) are controlled byte by byte.

## Tests

`tests/test_docker_*.py` of the server run against a fake Engine API (`tests/docker_fake_engine.py`) fed from
`fixtures/engine/*.json`; `fixtures/README.md` says which engine request maps to which file. The expected `/execute`
answers (`fixtures/expected/commands.v2.jsonl`, `commands.v1.jsonl`) and REST answers (`fixtures/expected/rest/*.json`)
are copied from the Node server (its generator writes them); the Python tests (`tests/test_docker_expected.py`) must
produce the same, byte for byte for the commands.

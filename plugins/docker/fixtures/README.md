# Docker plugin fixtures

Test data of the Docker plugin, shared by the three servers: the Python and .NET ports copy this folder and must give
the same answers (byte for byte for the command transcripts, as parsed JSON for the REST answers). Nothing here varies
from run to run: ids, times and sizes are fixed (the tests' clock is `2026-12-04T10:15:00Z`).

```
engine/      what the fake Docker Engine API answers (one JSON file per engine object)
compose/     the compose file of the stack `shop`. The labels say `/srv/shop/docker-compose.yml`, which does not exist on the
             machine: a test copies the file to `<tmp>/shop/docker-compose.yml`, serves the labels
             `com.docker.compose.project.config_files` with `/srv/` replaced by `<tmp>/`, sets `composeRoots` to `[<tmp>]`
             and writes `<tmp>/` as `/srv/` again in the output it compares (the `workingDir` labels stay `/srv/...`)
compose/fake-compose.sh   a fake `docker compose` CLI (POSIX sh) for the compose tests: it records its arguments, working
             folder and environment to `$FAKE_COMPOSE_LOG` and behaves by the sub-command and the project name (see the
             header of the script: `fail-*`, `slow-*`, `ansi-*`, `many-*`, `INVALID` in a file for `config`; the project is read from `-p` or `--project-name=`, the file from `-f` or `--file=`; the environment it records includes `DOCKER_HOST`, `DOCKER_CONTEXT`, `COMPOSE_FILE`, `TEST_LISTED`, `TEST_SECRET`, `HOME`, `PATH`; the tests list `FAKE_COMPOSE_LOG` and `FAKE_COMPOSE_DOWN_MARKER` in `composeEnv`, since the CLI gets a minimal environment); on `down` it
             writes the project to `$FAKE_COMPOSE_DOWN_MARKER`, after which the fake engine no longer lists that project.
             `config --format json` prints the `# fake-config: <json>` line of the file (`@CWD@` becomes the working folder), else `{"name":"<project>","services":{}}`.
             The `config` JSON the tests hand-write follows compose v2's `config --format json`: `name`, `services.<name>` with `volumes` as
             `{ type, source, target, read_only }` (absolute sources), `networks` (list or map of keys), `build` as `{ context, additional_contexts, ... }`
             with an absolute context, `labels` as a map, `container_name`, `scale` or `deploy.replicas`, and top-level `volumes`/`networks`/`secrets`/`configs`
             maps whose entries carry `name`, `driver`, `driver_opts`, `file`, `external`.
             A file that ends in `.json` (the private copy the plugin resolves again) is printed as it is. The `--no-env-resolution` flag changes
             nothing in the fake: the paths form is the same JSON (a service's `env_file`, `label_file` and `build.dockerfile` are written in the `# fake-config:` line).
             On `up` it records `up-file-mode=` and `up-file-content=` of the file it was given (the second private file: the checked config), and, when
             `DOCKER_CONFIG` is set (section 14.1: the registry logins), `docker-config=<DOCKER_CONFIG>` with the header of the call, then
             `docker-config-mode=`, `docker-config-folder-mode=`, `docker-config-plugins=<target>` (when `DOCKER_CONFIG/cli-plugins` is a link: it points to `$HOME/.docker/cli-plugins`, which the server's user has) and `docker-config-content=`: the `config.json` with every `auth` decoded and its password
             replaced by `***` (`{"auths":{"registry.example.com":{"auth":"ci:***"}}}`), so no log or transcript holds a password.
             The tests set `composeCommand` to the script. `compose/analytics.yml` is the file of the stack `analytics`
             (a folder under the root with no containers: listed as `down`)
expected/    what the plugin must answer for those engine answers
  *.jsonl        the `/execute` answers of the commands, output version 2 (`<name>.v2.jsonl`) and 1 (`<name>.v1.jsonl`)
  rest/*.json    the REST answers (compared as parsed JSON)
```

The fake engine for Node is `src/__tests__/docker/fake-engine.ts` (about 600 lines: read it for the exact rules). Its options `failRequests` (a request that fails with a status and message, matched by method, path and query) and `failCreatedStart` serve the failure scenarios (the restore after a failed start, a network that cannot be connected). The tests set the hex of the temporary names of a recreate with a counter (`toolbox-next-000001`, `toolbox-old-000001`), so no request or answer varies. The
expected files are written by `npm run generate:docker-expected` (`scripts/generate-docker-expected.ts`); the test
`src/__tests__/docker-expected.test.ts` fails when a committed file differs from what the code produces. The address of
the fake (a unix socket in a temporary folder) is replaced by `unix:///var/run/docker.sock`, and the temporary compose folder
by `/srv/`, in the output before it is written or compared.

Review rules (14.7): `container-scheduler.json` and `containers.json` carry a `com.docker.compose.config-hash` label on `scheduler` (a recreate must drop it); the fake compose's project `leak-*` echoes the logins it was given (the plugin blanks them in the operation's log); the scenarios `*-data-folder*` make a stack folder with a link to the server's data folder (the folder is ignored).

Private labels: the scenarios `*-private-label` serve `<system temporary folder>/qcli-docker-fixture/compose.json` as the `config_files` label of every container (option `configFilesLabel`; a port uses its own temporary folder): the plugin must answer the stack's managed file in `configFiles`, `composeFile` and in the containers' label, and no label at all when the stack has none (`jobs`).

Section 14 (registries, stack containers, the Console's lists) has its scenarios in `src/__tests__/docker/registry-scenarios.ts`
(added to the arrays of `transcripts.ts`; the expected files are `rest/registr*.json`, `rest/pull-private*.json`, `rest/network-connect*.json`,
`rest/stack-logs-*.json`, `rest/stacks-*.json`, `rest/container-spec-stack-*.json` and so on). The fixture logins are `engine/registries.json`; a
request body's `password` is written as `***` in the `request` line of every REST file (the engine of the fixtures sees the real one), and the
test `docker-registries.test.ts` fails when any fixture password, or its base64 form, appears in an expected file, an answer, an event, an audit
entry, a log or a compose record.

The scenarios run as an anonymous caller on a server that is not protected, so they set `allowUnprotected: true` (the
sign-in rule is off), except the ones that test the rule (`allowUnprotected: false`, answer 403 / `Error: the Docker plugin
needs a protected server (sign-in); see its allowUnprotected setting`).

## The data (engine/)

Containers (`containers.json` is `GET /containers/json`, each `container-<name>.json` its `GET /containers/{id}/json`):

| name | image | state | notes |
|---|---|---|---|
| `web` | `nginx:1.27` | running, healthy | stack `shop`, port 8080 -> 80 (IPv4 and IPv6), a bind mount, `API_TOKEN` in its environment |
| `db` | `postgres:17` | running, healthy | stack `shop`, volume `shop_pgdata`, `POSTGRES_PASSWORD` |
| `cache` | `redis:7` | paused | stack `shop`, volume `shop_cache` |
| `scheduler` | `shop/jobs:2.3` | running, unhealthy | stack `jobs`, restart policy `on-failure:3`, two compose files |
| `worker` | `shop/jobs:2.3` | exited (1) | stack `jobs` |
| `toolbox` | `alpine:3.20` | running | standalone, TTY (its logs have no stderr stream); the container the edit scenarios use: entrypoint `sleep`, a secret-like env (`API_KEY`), a published port, a named volume, an anonymous volume, a read-only bind, a tmpfs, limits, `on-failure:3`, `capAdd NET_ADMIN`, `no-new-privileges` and two settings no spec expresses (`OomKillDisable`, `GroupAdd`) |
| `internal-agent` | `qodalis/agent:1` | running | standalone, label `qodalis.hidden=true`: the tests hide it (`hide: ["internal-*"]`) |
| `postgres-prod` | `postgres:17` | running, healthy | standalone, volume `prod_pgdata`: the tests protect it (`protect: ["postgres*"]`) |

The ids of `web` and `cache` share the prefix `aa11bb` (an ambiguous reference); ids of every other object are the
SHA-256 of `container:<name>`, `image:<name>`, `network:<name>`.

Other files:

| file | what it is |
|---|---|
| `version.json`, `info.json`, `df.json` | `GET /version`, `GET /info`, `GET /system/df` |
| `images.json` | `GET /images/json`: nginx (two tags), postgres, redis, shop/jobs, alpine, qodalis/agent, `busybox:musl` (unused), one dangling image |
| `volumes.json` | `GET /volumes` (and one volume): `shop_pgdata`, `shop_cache`, `prod_pgdata` in use, `old_data` and `jobs_state` unused |
| `networks.json` | `GET /networks` and `GET /networks/{id}` (the same objects, with their `Containers`): `bridge`, `host`, `none`, `shop_default`, `jobs_default`, `backnet` (internal), `lan` (driver macvlan, id `c4e8a1d2…d8e9`, used by the running `scheduler`, so a prune keeps it; for the external-network rule) |
| `events.json` | `GET /events`, oldest first; the fake keeps those between `since` and `until` (one event is older than an hour, one is of the hidden container, one is a `network connect` whose `attributes.container` is the id of the hidden container) |
| `logs-<name>.json` | the lines of a container's log `{ stream, time, text }`, oldest first; the fake frames them (8-byte header per line, stdout 1 / stderr 2; raw text for a TTY container) and applies `tail`, `since`, `timestamps` |
| `stats-<name>.json` | the samples of `GET /containers/{id}/stats?stream=0`; the fake answers the n-th call with sample n mod length (two samples per container: the plugin takes two) |
| `pull-<repo>.json` | the progress lines of `POST /images/create` (`/` in the repo becomes `_`); the first four lines are sent at once, the rest after the test releases the pull; `pull-broken_image.json` ends with an `error` line; any other repo is `404 pull access denied` |
| `image-delete.json`, `images-prune.json`, `volumes-prune.json` | the answers of `DELETE /images/{id}` and of the image and volume prunes (there is no file for the network prune: the plugin never calls the engine's `POST /networks/prune`, it removes the unused custom networks itself with `DELETE /networks/{id}`, and a fake that is called for it answers 500) |
| `registries.json` | the one fixture login per registry the fake engine accepts: `registry.example.com` (`ci`), `ghcr.io` (`octo`) and `docker.io` (`hubuser`, plus `privateRepos`: `acme/private`), each `{ username, password }` |
| `pull-registry.example.com_team_app.json`, `pull-acme_private.json` | the pulls of the private image `registry.example.com/team/app:1.0` and of the private Docker Hub repo `acme/private` (the fake answers 401 for them unless `X-Registry-Auth` carries the fixture login of their registry; every image of a registry listed in `registries.json` is private, on Docker Hub only `privateRepos`) |
| `image-config.json` | the `Config` (defaults) of each image repo, by repo name (`nginx`, `postgres`, `redis`, `alpine`, `busybox`, `shop/jobs`, `qodalis/agent`): what `GET /images/{ref}/json` answers and what the fake's create merges into a new container (Cmd, Entrypoint, Env, Labels, WorkingDir, User, Healthcheck, StopSignal) |
| `exec.json` | `default` and per-command (`commands`, key: the words joined by spaces) results of a non-interactive exec: `frames` (stdout/stderr), `exitCode`, `hang` (never finishes), `bigOutput` (more than 1 MB); `interactive` is the script of a TTY session: a greeting, every input echoed with `echoPrefix`, the input `exitOn` ends it with `exitMessage` |

## Which engine request answers from which file

| plugin call | engine request | file / rule |
|---|---|---|
| hosts, info | `GET /version`, `GET /info`, `GET /containers/json?all=1` | `version.json`, `info.json`, `containers.json` |
| df | `GET /system/df` | `df.json` |
| events | `GET /events?since=&until=` | `events.json` filtered by time |
| containers, stacks, references | `GET /containers/json?all=1` (`all=0`: running, paused and restarting only; `filters={"id":[...]}`) | `containers.json` |
| container detail | `GET /containers/{id or name or prefix}/json` | `container-<name>.json`, else 404 `No such container: <ref>` |
| logs | `GET /containers/{id}/logs?stdout=1&stderr=1&tail=&since=&timestamps=` | `logs-<name>.json` |
| stats | `GET /containers/{id}/stats?stream=0&one-shot=1` (twice) | `stats-<name>.json` |
| start, stop, restart, kill, pause, unpause | `POST /containers/{id}/<action>` | 204; 304 for start of a running and stop of an exited container; 409 for pause of a container that is not running, unpause of one that is not paused, kill of one that is not running, start of a paused one |
| rm | `DELETE /containers/{id}?force=&v=` | 204; 409 for a container that is not exited without `force` |
| exec | `POST /containers/{id}/exec`, `POST /exec/{id}/start` (upgrade to a raw stream), `GET /exec/{id}/json`, `POST /exec/{id}/resize` | `exec.json`; 409 for a container that is not running |
| images | `GET /images/json` | `images.json` |
| pull | `POST /images/create?fromImage=&tag=` | `pull-<repo>.json`; a pulled `repo:tag` exists afterwards for `GET /images/{ref}/json` and the create (it is not added to `images.json`'s list) |
| registry login | `POST /auth` body `{ username, password, serveraddress }` | `registries.json` by the normalized server (`docker.io` for the Docker Hub names): 200 `{ IdentityToken: "", Status: "Login Succeeded" }`; any other login 401 `Get "https://<server>/v2/": unauthorized: incorrect username or password` (`registry-1.docker.io` for Docker Hub) |
| pull with a login | `POST /images/create` with `X-Registry-Auth` | the decoded header is kept on the recorded request (`registryAuth`); a private repo without the fixture login of its registry: 401 `Head "https://<registry>/v2/<repo>/manifests/<tag>": unauthorized: authentication required` |
| image inspect | `GET /images/{ref}/json` (a name with its slashes, a tag, an id or a prefix) | `{ Id, RepoTags, Config }` from `images.json` and `image-config.json`; 404 `No such image: <ref>` |
| create | `POST /containers/create?name=&platform=` | keeps the container in memory (state `created`): id `sha256('created:<n>')`, `n` counting the creates of the run; name conflict 409 `Conflict. The container name "/x" is already in use by container "<id>"...`; unknown image 404 `No such image: <ref>`; the image's `Config` is merged as the engine does (Env by name, Labels, Cmd cleared by an entrypoint without a command, Hostname the id's first 12); `Mounts` derive from `HostConfig.Mounts` (a volume without a source gets a name from the id and the target); `NetworkSettings.Networks` from `NetworkingConfig` or the mode (404 `network <n> not found`); option `failCreatedStart` makes every start of a created container 500 |
| rename | `POST /containers/{id}/rename?name=` | 204; 409 conflict as above; a renamed fixture container is listed under its new name (its inspect, logs and stats files are still found by the original name), and a removed one that was renamed is no longer listed |
| update | `POST /containers/{id}/update` | 200 `{ Warnings: [] }`; the body is applied to a created container's `HostConfig` |
| connect | `POST /networks/{id}/connect` | 200; 404 for an unknown network or container; the endpoint (and its `Aliases`) is added to a created container |
| disconnect | `POST /networks/{id}/disconnect` | 200; 404 for an unknown network or container; the endpoint is removed from a created container (400 `container <id> is not connected to network <name>` when it has none); a running created container shows in the network's `Containers` while it is connected |
| start, stop, ... of a created container | `POST /containers/{id}/<action>` | follow the created container's own state (`created` -> `running` -> `exited`), same statuses as for a fixture container |
| rmi | `DELETE /images/{id or tag}?force=` | `image-delete.json`; 404 `No such image: <ref>`; 409 when a container uses the image and `force` is off |
| images prune | `POST /images/prune?filters={"dangling":[...]}` | `images-prune.json` |
| volumes | `GET /volumes`, `GET /volumes/{name}` | `volumes.json` plus the volumes the test created; 404 `get <name>: no such volume` |
| volume create / rm / prune | `POST /volumes/create`, `DELETE /volumes/{name}`, `POST /volumes/prune` | created volumes are kept in memory; 409 `remove <name>: volume is in use - [ids]` for a volume a container mounts; the prune answers `volumes-prune.json` (with `oldVolumePrune` it rejects the `all` filter with 400) |
| networks | `GET /networks` (`filters={"label":["k=v"]}`), `GET /networks/{id or name}` | `networks.json` plus the networks the test created; 404 `network <ref> not found` |
| network create / rm / prune | `POST /networks/create`, `DELETE /networks/{id}`; prune: `GET /networks`, `GET /containers/json?all=1`, then `DELETE /networks/{id}` for each unused custom network | created networks in memory; 403 for `bridge`, `host`, `none` and for a network with a running container (a stopped container has no endpoint) |

The fake is stateless apart from created and removed volumes and networks, containers made by `POST /containers/create` (kept in memory, with their state), renames, pulled images, and which containers were stopped or removed (only so that `rm` after `stop` and a network removal after its containers' removal work), so after `stop` a container is still
`running` in the next list: the answers of the plugin to an action show the state of the fixture.

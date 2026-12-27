# qodalis-cli-server-plugin-tasks

Tasks for the Qodalis Python server: projects with a board, a workflow of statuses, labels, members and roles, and tasks with
a readable reference (`RB-42`), assignees, priority, dates, subtasks, comments with mentions, an activity log and
watchers. Plugins can add their own kinds to a person's **My work** list (see Other plugins). HTTP API at
`/api/v1/qcli/tasks`; the Console page (module `tasks`, group Operations, permission `tasks:use`, widget slot `menu`: the Console loads the module's menu badge, the count of `GET /my-work/count`) is built from `@qodalis/console-module-tasks` and served by the server at `/qcli/modules/tasks`: `python scripts/copy_console.py` puts its build into `qodalis_cli_tasks/console/` (from the folder `TASKS_CONSOLE_DIST` names, a sibling `qodalis-console` checkout, or the installed npm package), `set_console_dir(dir)` points the builder at another build and `set_console_dir(False)` leaves the page out.

## Install

```python
from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_tasks import CliTasksBuilder

result = create_cli_server(CliServerOptions(...))
result.mount_plugin(
    CliTasksBuilder()
    .use_database(databases_plugin.databases, "main")  # or .use_memory()
    .set_scheduler(jobs_plugin.scheduler)
    .build()
)
```

Or as a plugin entry (`tasks`, with the option `database`). The plugin **needs the users plugin** (who
is who, groups, names for assignees and mentions) and the databases plugin; add the jobs plugin before it to run the
daily cleanup (`tasks.cleanup`) and the due reminders (`tasks.reminders`) as jobs, otherwise a daily timer does the cleanup and
there are **no due reminders** (see Notifications). The days of the plugin are the calendar days of its **time zone** (setting `timeZone`, builder `set_time_zone`; default: the zone of the server): see Due dates. Without a database setting the tasks are kept
in memory and lost on a restart (an attention notice says so). The Python demo (`demo/main.py`) mounts it on its SQLite database with a project `DEMO`.

## Permissions

| Permission | What it allows |
|---|---|
| `tasks:use` | Use the plugin: see public projects (as a viewer), create projects (setting `allowProjectCreation`), be added to projects |
| `tasks:admin` | Admin in every project, delete a project, see every project; implies `tasks:use` |

Inside a project a person is `viewer` (read, and watch a task), `member` (create and change tasks, comment, move) or `admin` (project,
members, statuses, labels, delete tasks, delete others' comments). A role comes from the person or from a group of theirs;
the best one counts. A public project is `viewer` for every `tasks:use` holder.

A project, task or comment the caller may not see answers **404 `not_found`**, the same body and the same reads as one that
does not exist. An account with neither permission gets 403 on every route. Too low a role is 403 `forbidden`.

One exception, while project keys are unique across the server: creating a project with a key that is taken answers 409
`key_taken` whether or not the caller can see that project. So an account that may create projects can tell that a key
exists (and nothing else about the project); with `allowProjectCreation: admins` only `tasks:admin`, who sees every project
anyway, can ask.

## Routes

All under `/api/v1/qcli/tasks`. Lists are `{ items, total }` with `page`/`size` (default 20, at most 100).

| Route | Needs | What |
|---|---|---|
| `GET/POST /projects`, `GET/PUT /projects/{key}` | use / viewer / admin | List (`?archived=true\|false\|all`), create, read, change (`expectedVersion`) |
| `DELETE /projects/{key}?confirm={key}` | `tasks:admin` | Delete a project with its tasks |
| `POST /projects/{key}/archive`, `/unarchive` | admin | An archived project refuses writes (409 `project_archived`) |
| `GET/PUT /projects/{key}/members` | viewer / admin | Members (users or groups) with roles |
| `GET/POST /projects/{key}/statuses`, `PUT .../statuses/{id}`, `PUT .../statuses/order`, `DELETE .../statuses/{id}?moveTo=` | viewer / admin | Workflow: each status is `todo`, `active` or `done`; at least one `todo` and one `done` stay |
| `GET/POST /projects/{key}/labels`, `PUT/DELETE .../labels/{id}` | viewer / admin | Labels |
| `GET /projects/{key}/board`, `GET .../board/{statusId}` | viewer | First 50 tasks per status by rank with totals; the pages of one status |
| `GET /tasks` | viewer | Filters `project`, `status`, `category`, `assignee` (`me`), `reporter`, `label`, `priority`, `due` (`overdue`, `today`, `week`, `none`: see Due dates), `parent`, `q`, `sort`, `page`, `size` |
| `POST /tasks`, `GET/PUT /tasks/{ref}`, `DELETE /tasks/{ref}?expectedVersion=` | member / viewer / member / admin | A task by `KEY-n` or id; writes carry `expectedVersion` (409 `conflict` with the current task) |
| `POST /tasks/{ref}/move` | member | `statusId` with `before` / `after` neighbours (the rank is planned inside the write; a tie renumbers the column once); no version needed; a status deleted meanwhile is 409 `conflict` |
| `POST /tasks/bulk` | member, per task | Up to 200 refs; each is checked on its own and answered in `results`; each change applies to the task's current version: a version conflict re-reads the task and applies the change once more, a second conflict is that item's `conflict`, an unexpected error is `{ ref, ok: false, error: "internal" }` (logged, nothing of it in the answer) and the other items go on; one notification per person for the whole request, sent after the loop |
| `GET/POST /tasks/{ref}/comments`, `PUT/DELETE .../comments/{id}` | viewer / member | Comments; `@name` mentions are checked when they are added (a mention already in the text stays valid when that person later loses access) |
| `GET /tasks/{ref}/activity` | viewer | One row per field change (who, when, field, from, to) |
| `PUT/DELETE /tasks/{ref}/watch` | viewer | Watching (the reporter and assignees watch automatically) |
| `GET /my-work` | use | The caller's work (`assigned`, `due` (today plus 3 days, and every overdue one), `mentioned`, `watching` and kinds other plugins add) |
| `GET /people?project=` | viewer | Who may be assigned and mentioned in the project: for a project that is not private every enabled account with `tasks:use` or `tasks:admin`, for a private one its members (users and groups) and the accounts with `tasks:admin`; `q` filters by name; paged |
| `GET /my-work/count` | use | Counts only, for a menu badge: `{ total, totals, unavailable, timeZone, today }` (`timeZone` is the tasks time zone, `today` its calendar day `YYYY-MM-DD`, never cached); `total` is what is waiting on the person (assigned, mentioned and every kind of the providers; `due` is part of `assigned`, `watching` is for information); cached 10 seconds per person, dropped by any task write and by the person's own reading of mentions |
| `POST /my-work/mentions/read` | use | `{ refs: ["RB-42", ...] }` (task refs or ids; a task the caller cannot see is skipped; `ids` is the old name of `refs`) or `{ "all": true }` (`{ "ids": "all" }` too); answers `{ marked, mentioned }`: `marked` is the number of the caller's own mentions that changed (a task they cannot see, a deleted one or one already read counts for nothing), `mentioned` what is still unread. This is the only way a mention becomes read: **a read never writes**, so `GET /tasks/{ref}`, `tasks_get`, `todo show` and the lookups of the commands leave the mentions as they are (the Console's task drawer calls this for the task it opens) |

A body field the API does not know is ignored (a client may send back what it read). `PUT /tasks/{ref}` also takes `addAssignees`, `removeAssignees`, `addLabels` and `removeLabels` (people and labels by id or name; the final lists are worked out from the task as it is, a full `assignees` or `labels` in the same body wins), and `GET /tasks` takes `category=open` (every status that is not `done`).

Limits (400 `invalid_field` naming the field): title 300, description and comment 50000 characters (Unicode code points),
20 statuses and 50 labels per project, 20 assignees and 10 labels per task, 200 refs per bulk call. Subtasks are one level
deep, in the same project. Deleting a task is soft (kept `deletedTaskDays`, default 30, then removed by the cleanup).

## Events

Published on the event bus with the audience `authenticated`, narrowed per event to the accounts that can see the project
(members, groups, `tasks:admin`; everyone with `tasks:use` for a public project). Data: `projectId`, `projectKey`, `ref`,
`taskId`, `actor`, `version`, `fields` (names only, never values).

`task:created`, `task:updated`, `task:moved`, `task:deleted`, `task:commented`, `task:project-changed`, and `task:mentions-read` (to the person who read their mentions only: `actor`, `marked`; the Console refreshes its badge on it).

Every change of a task's status is a move: the move route, a `PUT` with `statusId`, a bulk change and a status deleted with
`moveTo` each publish `task:moved` (for the delete, one per task) with `fromStatusId`, `toStatusId`, `fromCategory` and
`toCategory`, and raise the task's `version`. Other fields changed in the same `PUT` are a `task:updated`. Changing the
category of a status sets or clears `completedAt` of its tasks and raises their versions, and publishes only
`task:project-changed`.

## Cache

Boards and lists are cached through the server cache for 10 seconds under the tag `tasks:project:<id>` (cross-project lists
under `tasks:lists`) and dropped by the plugin's own writes and by the `task:*` events. The user directory (names, groups,
permissions) is read through the server cache too: 30 seconds in the memory of each copy, dropped on the users plugin's
`user:*` and `group:*` events, so a bulk of 200 tasks or a page of a list reads it once.

## Due dates

A due date is a **calendar day**, not an instant (`dueAt` has no time of day in this version). Every input (routes, bulk, the `todo`
commands, the MCP tools, flow steps) takes `YYYY-MM-DD` or an ISO date-time and keeps only the date part exactly as written
(`2026-12-30T23:15-08:00` is 30 December); it is stored and answered as `YYYY-MM-DDT00:00:00.000Z`, which names the day, so
everyone sees the same day whatever their time zone. `dueAt` also takes words, in the routes (`POST /tasks`, `PUT /tasks/{ref}`, bulk), the
MCP tools and the commands alike, ignoring case and surrounding spaces: `today`, `tomorrow`, `yesterday`, a day of the week (`fri`,
`friday`: the next one after today, so on a Friday it is in 7 days) and an offset `+3d`, `-2d`, `+2w` (up to 4 digits). They are counted
from today in the **tasks time zone** by the service, which answers the resolved day. `null` clears the date; `none`, `clear` and `-` are
only the command line's words for it (the commands turn them into `null`) and the API refuses them, like any other text that is not a
date, with 400 `invalid_field` on `dueAt`.

"Today" is the calendar day in the tasks time zone, for every judgement of the plugin: a task is **overdue** when its day is
before today and its status is not done (a task due today is not overdue); `due=today` is the day equal to today; `due=week` is
today up to today plus 6 days; My work's `due` is every open assigned task due up to today plus 3 days (overdue ones included); the
daily reminders look at the same days. `startAt` takes the same words and days (`POST /tasks`, `PUT /tasks/{ref}`, `tasks_create`,
`tasks_update`, `todo add|edit --start`; a word is answered as the day `YYYY-MM-DDT00:00:00.000Z`; `null` clears, `none` is refused by the API),
but it is still an instant: an ISO date-time is kept with its time of day (a start after the due day is refused: the days are compared).

## Status names

A status in a filter or a command is a name or an id. A name is matched by the commands' matcher: case is ignored, and spaces, dashes and
underscores are one separator, a run of them counting as one (`in-progress`, `IN_PROGRESS` and `In progress` are the same status; `inprogress`
is not). `GET /tasks?status=`, `tasks_list`, `todo ls --status`, `todo move` and `tasks_move` all use it, for one project and across projects
(the same name in several projects finds all of them); an id matches exactly. The commands and tools that pick a label by name use the same
matcher. `POST /tasks/bulk` takes `set.statusId` as an id only: a name is answered per task as `invalid_field`. The store does it in one
statement on every database.

## Projects: role and member

Every project answer (`GET /projects`, `GET /projects/{key}`, create, update, archive, the 409 body, `tasks_projects`) carries `role` and
`member`. `role` is the caller's role in the project, which `tasks:admin` and a public project give without a place in the members list;
`member` is true when the account, or one of its groups, is in that list. A client that keeps a personal project (private, the account itself an
admin member) can tell it from one the account only administers. A project key is compared exactly, also on databases that compare text
without regard to case.

## Settings

| Key | Default | What it does |
|---|---|---|
| `database` | empty | A database of the databases plugin (tables `QcliTasksProjects`, `Members`, `Statuses`, `Labels`, `Tasks` (with `DeletedAt`), `Assignees`, `TaskLabels`, `Comments`, `Activity`, `Watchers`, `Mentions` (`Id`, `TaskId`, `CommentId`, `UserId`, `ById`, `At`, `ReadAt`, behind the `mentioned` kind of My work) and `ReminderRuns` (`Day`, `StartedAt`: the days the reminders ran); migration source `qcli-tasks`, migration `1` the tables of projects and tasks and `2` the reminder runs); empty: in memory |
| `timeZone` | the server's | The IANA time zone (`Europe/Chisinau`) whose calendar days decide what is overdue, due today or this week, My work's `due` and the reminders, which the job is registered with (needs a restart); a name that is not a time zone is ignored with a warning |
| `allowProjectCreation` | `everyone` | `everyone` (every `tasks:use` holder) or `admins` (only `tasks:admin`) |
| `deletedTaskDays` | 30 | Days a deleted task is kept before the cleanup removes it |
| `defaultStatuses` | six: Backlog, To do, In progress, Review, Done, Cancelled | The workflow of a new project (JSON list of `{ name, category, color? }`) |
| `flowTasksPerRun` | 100 | The most tasks the steps of one run of a flow create; the next `tasks.create` fails with `limit_reached` (0 = no limit) |
| `flowTasksPerHour` | 1,000 | The most tasks the steps of one flow create in an hour, over all its runs (0 = no limit) |
| `notifyAssigned`, `notifyMentioned`, `notifyComments`, `notifyStatus`, `notifyDue`, `notifyOverdue` | all on | Whether each kind of notification is sent (see Notifications) |

## Notifications

Sent through the server's notifications service (the Console's bell) to the person named, with a link to the task
(`/x/tasks?task=RB-42`); each situation is its own notification (its key is the kind, the task, the person and what happened: the
task's version, the comment), so telling the same thing twice changes nothing.

| Kind (`kind`) | Who is told | When |
|---|---|---|
| `tasks.assigned` | The people newly assigned | A task is created with assignees, or an update/bulk/command adds some |
| `tasks.mentioned` | The people newly mentioned | A description or comment that names `@them` (editing keeps the mentions already there quiet); the mention is also unread in My work until it is marked read |
| `tasks.comment` | The assignees and watchers of the task | A comment is added (not to its author, not to someone it mentions: they get `tasks.mentioned`) |
| `tasks.status` | The watchers of the task | Its status changes (move route, `PUT`, bulk, `todo done`) |
| `tasks.reminders` | The assignees of open tasks | One digest per person per day from the daily job: "2 tasks are due tomorrow, 1 is overdue" (key `tasks.reminders:<userId>:<day>`, linking to My work) |

Rules:

- Never for the person's own action; never to someone who cannot see the project **when it is sent** (the access is read at that moment; a person who lost access gets nothing further, a disabled account or one without `tasks:use` neither); one notification per person per write (the first kind of the table names them).
- **They never fail or delay a write.** They are made after the write was committed and answered, without being awaited: reading the watchers and the user directory happens in that step, each notification is sent in its own guard (one that fails does not stop the others) and a failure is logged.
- **One notification per person per bulk request**: "ann assigned you 12 tasks" with the first refs (a request that changes one task reads like a single write). A person named by several kinds gets the first kind of the table.
- Texts are in English and each kind is switched on or off **for everyone** with the settings `notifyAssigned`, `notifyMentioned`, `notifyComments`, `notifyStatus`, `notifyDue`, `notifyOverdue` (the last two decide whether the digest carries "due tomorrow" and "overdue"). Switches per person and the 11 languages come when the server's notifications service has preferences per person.
- **The server's notifications service** keeps at most 200 per recipient and 500 that are addressed to everyone, so a busy source cannot push out the server's own notices; it writes its file 250 ms after a change and when the server shuts down. **Notifications are kept per copy of the server** (in its memory and its file): a person sees what the copy they ask holds, and write-time notifications land on the copy that served the write. A shared store is a later item.

**The daily reminders need the jobs plugin.** One job, `tasks.reminders`, runs every day at 08:00 in the tasks time zone (cron
`0 8 * * *`, registered with that zone; changing the zone of the job in the jobs plugin moves the hour it fires, not the days the
digest is computed for, which follow the plugin's `timeZone`). Each person is told once a day: the open, not deleted tasks they are
assigned that are due tomorrow, and those that became overdue in the last 7 days; a task in a done status, in an archived project or
deleted is left out, and so is a project the person can no longer see. When the new digest is sent, the digest of an earlier day is
withdrawn, and so is the one of a person with nothing left to say. **The job runs once per day per deployment**: before sending it
inserts the day into the table `ReminderRuns`, and the copy of the server whose insert fails because the row exists skips the run
(rows older than 30 days are removed by the same job). After downtime at 08:00 the job runs at its next time and does not catch up
on missed days (a task overdue stays in the digests for 7 days). Without the jobs plugin there are no reminders (the other kinds are
not affected). Nobody is told when the server has no notifications service or no users plugin.

## Terminal: `todo`

The plugin registers the command tree `todo`, so `server exec`, scripts and agents use the same verbs as the routes (every command
goes through the same service methods, so permissions and project roles are the routes'; an account with neither `tasks:use`
nor `tasks:admin` is refused with `requires tasks:use`, a project it cannot see is `not found`). Every command takes `--json`
(the answer of the matching route); without it the output is v2 (tables, key-values).

| Command | Does | Route it matches |
|---|---|---|
| `todo ls` | My open tasks, soonest due first. `--project KEY` (`-p`), `--all` (every task of the projects you see, not only yours and the open ones), `--status NAME`, `--label NAME` (`-l`), `--assignee @user` (`-a`; `me`), `--priority`, `--pending` (not done), `--completed`, `--overdue`, a text or a ref, `--sort`, `--page`, `--size` | `GET /tasks` |
| `todo add "title"` | `-p KEY` (default: your only active project you can write to, role member or admin), `-a @user` (repeat or comma), `-l label`, `--due DATE`, `--start DATE`, `--priority`, `--status`, `--description`, `--parent` | `POST /tasks` |
| `todo edit <ref> ["title"]` | `--due DATE\|none`, `--start DATE\|none`, `--priority`, `--status`, `--description`, `-l +x -y` and `-a +@u -@u` (+ adds, - removes, none adds) | `PUT /tasks/{ref}` |
| `todo done <ref>` | Moves to the project's first `done` status | `POST /tasks/{ref}/move` |
| `todo toggle <ref>` | Done to the first `todo` status, anything else to the first `done` status | `POST /tasks/{ref}/move` |
| `todo rm <ref> --yes` | Deletes (project role admin) | `DELETE /tasks/{ref}` |
| `todo show <ref>` | The task, its description and its first 20 comments (it does not read your mentions) | `GET /tasks/{ref}`, `.../comments` |
| `todo move <ref> <status>` | A status of the project by name (`in-progress`, `"In progress"`) or id | `POST /tasks/{ref}/move` |
| `todo assign <ref> @user ...` | Adds people (`--only`: they become the only assignees) | `PUT /tasks/{ref}` |
| `todo comment <ref> "text"` | A comment; `@name` mentions | `POST /tasks/{ref}/comments` |
| `todo board [KEY]` | A table per status (the first 50 tasks); without a key, your only project | `GET /projects/{key}/board` |
| `todo projects` | Key, name, your role, open and all tasks | `GET /projects` |

Refs are written in any case (`rb-42`) or as the id. Dates: an ISO date or time (`2026-12-30`, `2026-12-30T08:15Z`), `today`,
`tomorrow`, `yesterday`, a weekday (`fri`, `friday`: the next one after today, so on a Friday it is in 7 days), `+3d`, `-1d`,
`+2w`; `none` clears (`edit`). The words count from today in the tasks time zone, and an ISO text keeps its date part (see Due dates). **An option the command does not know is an error** (`unknown option --asignee`, exit code 1), never ignored. A status is named by id or by name, ignoring case, spaces, dashes and underscores, the same way in every command and tool. `edit`, `add` and `assign` read the
raw command line (a repeated flag, signed values and a title starting with a dash survive); a caller that sends only structured
`args` and `positionals` is understood too. The commands write on the version they read (and read again when someone wrote in between);
the routes keep `expectedVersion`.

The web terminal's own `todo` plugin keeps the bare name `todo` (a local command wins over a server's). Its server mode (`todo use server`, web-cli#246) works on the tasks plugin of a connected server. This server's commands also run as `<server-name>:todo ...` and `server exec ... todo ...`, which run the server's own command tree.

## MCP tools

With the server's MCP endpoint on (`mcp=True`): `tasks_my_work`, `tasks_list`, `tasks_get`, `tasks_create`, `tasks_update`,
`tasks_move`, `tasks_comment`, `tasks_projects`. The same service, the same permissions and project roles (a tool never sees
a project the caller cannot); a refusal is an error result with the route's body (`{ error: "forbidden", ... }`). The
four reads are annotated `readOnlyHint: true`; the four writes are not, so the server's read-only switch (`CliMcpOptions(read_only=True)`,
`QCLI_READ_ONLY`) hides and refuses them. Schemas carry the limits (title 300, description and comment 50000, 20 assignees, 10
labels, page size 1-100). People, labels and the status are written by name; `tasks_update` takes `expectedVersion` to fail with a
conflict when someone changed the task meanwhile, and `tasks_move` takes `before` / `after` for a place in the column.
`tasks_projects` lists each project's statuses and labels, the names a write takes. A tool reads like the routes: `tasks_get` does not read the caller's mentions. A date is `YYYY-MM-DD`, an ISO date-time (its date part counts), `today`, `tomorrow`, `yesterday`, a weekday or `+3d`/`-2d`/`+2w`, counted in the tasks time zone; `tasks_update` clears `dueAt` with `null` (`none` is refused). The `todo` commands are **not** offered as MCP tools next to these (the server's commands provider skips a command that sets `expose_to_mcp = False`), so there is no delete over MCP. A scoped API token (`qcli_pat_…`) that lacks `tasks:use` is refused by every tool, though its owner holds it.

## Other plugins

`service.my_work.register({"source": ..., "kinds": [...], "list": ..., "count": ...})` on the shared service `tasks` (`context.services.get("tasks")`, or
`builder.plugin_services` of the server) adds kinds to **My work** and to its count. A provider that takes longer than 2 seconds
(or fails) is named in `unavailable` and the rest still answers. A provider may name `invalidate_on`, event types that change its counts:
the cached My work counts are dropped when one is published.

## Flows

With the flows plugin mounted (in either order; neither imports the other) the plugin adds steps and a trigger to flows, and flows adds
**Approvals** to My work. Without the other plugin nothing is registered and nothing changes.

- **A flow acts as itself.** A step is a caller of kind `flow`: it holds the permissions the flow was granted (without `tasks:use` it fails
  `forbidden`, `requires tasks:use`) and sees a project only when it is a **member of kind `flow`** (subject id = the flow's id, role
  `viewer`, `member` or `admin`; a public project is not open to it, `tasks:admin` granted to the flow is). A viewer flow reads and waits, it does not
  write; a project the flow cannot see is 404 `not_found`. A project admin adds a flow in the members list (`PUT /projects/{key}/members`
  with `{"kind": "flow", "subjectId": <flow id>, "role": ...}`; the answer names it); adding one needs the flow to exist and the person to hold `flows:read`
  (a flow already in the list stays when someone else saves it), the picker is `GET /api/v1/qcli/flows?q=` (flows the person may read), and a
  project keeps at least one admin that is a person or a group. A deleted flow is removed from every project (`flow:deleted`).
- **What shows.** Reporter, comment author and the actor of the history read `Flow: <name>` (the id kept is `flow:<flowId>`; a flow that no
  longer exists reads `Flow: (deleted)`). A task made by a step has `source: flows` (a body's own `source` is ignored) and a `sourceRef`: `tasks.create` sets `<runId>:<nodeId>:<visit>` (a retry of the step answers the existing task), while a task created by a command or tool that a step runs gets `<runId>` and is never deduplicated (two `todo add` in a run make two tasks),
  and the events of a step carry `actor: {id, name, flowId, runId}`, `correlationId` of the run and `hops` one more than the run's.
- **Steps** (group Tasks, they need `tasks:use` in the flow's permissions; every text takes templates; a failure leaves the step with the
  code of the cause, so `on_error` and retries apply; names are matched as the commands do):

  | Step | Settings | Output |
  |---|---|---|
  | `tasks.create` | `project`\*, `title`\*, `description`, `status` (name), `priority`, `assignees`, `labels` (names), `due`, `start`, `parent` | the task (`ref`, `id`, `status`, ...) |
  | `tasks.update` | `ref`\*, `title`, `description`, `priority`, `due`, `clearDue`, `start`, `clearStart`, `assignees`, `addAssignees`, `removeAssignees`, `addLabels`, `removeLabels` | the task |
  | `tasks.move` | `ref`\*, `status`\* (name) | the task |
  | `tasks.comment` | `ref`\*, `body`\* | the comment (`id`, `author`, `body`, `ref`) |
  | `tasks.wait` | `ref`\*, `status` or `category` (default `done`), `timeout` (default 7 days, longest 30 days) | the task; ports `out`, `timeout`, `deleted` |

  `due` and `start` take the words of section "Due dates"; people are account ids or user names (`@name` too). Error codes: `not_found`, `forbidden`,
  `invalid_field` (also an unknown status or label name), `invalid_request` (`tasks.update` with nothing to change), `project_archived`, `conflict`,
  `config_error`, `limit_reached`, `aborted`. `tasks.update` and `tasks.move` write on the task's current version and try once more on a version
  conflict; the second conflict fails with `conflict`.
- **`tasks.wait` does not poll.** It registers waits for `task:moved`, `task:updated` and `task:deleted` of the task (rows of the flows
  plugin's event waits: they survive a restart and any copy delivers). On each event the task is read again as the flow: reached the status (by
  name) or the category: `out`; gone or no longer visible: `deleted`; else it keeps waiting. A task already there leaves by `out` at once.
- **`trigger.task`.** `on` (one or more of `created`, `moved`, `commented`), `project`\* (key), and for `moved` `toStatus` (name) or
  `toCategory` (not both). It fires only when the flow is a **member** of the project, for a comment that was added (not edited or deleted), and the
  run's input is `{event, task, comment?, actor: {id, name, kind: "user" | "flow", flowId?, runId?}}` (also `trigger.input`). **No
  self-trigger:** a change made by a step of the flow never starts that flow; another flow's change does. **Depth:** the event carries
  `hops`; events at depth 5 or more start nothing (the sixth link of a chain of flows is dropped and counted in the flows plugin's drops).
  The pure rules (filter matching, self-trigger, depth, wait resolution) are the shared vectors `2026-12-27-tasks-flows-vectors.json`.
- **Approvals** are a My work kind (`approval`, source `flows`): one item per open flow task the person may act on, with `totals.approval` and in
  `total`; acting on one is in flows' own page and routes. `GET /my-work/count` drops its cached answer on the flows events that open or close a
  task. Without the flows plugin `kind=approval` is refused like any unknown kind.
- **Run data and publishing.** A flow that is a member of a private project has its runs' input, outputs, variables and error texts hidden from callers
  who cannot see the project (`dataHidden: true`; `flows:admin` does not bypass, `tasks:admin` does). Publishing, enabling and every start of something that was not published as it is (the draft, a version other than the published one, a debug run
  with mocks or overrides) of such a flow needs the flow's role there (or `tasks:admin`), else 403 `forbidden`; a version that grants `tasks:admin` to a flow needs a caller who holds it.
  Validation warns `tasks_use_missing` and `not_a_member`.

### Everything a run does to tasks acts as the flow

Commands (`todo ...`) and MCP tools that a step of a run executes use the flow as the caller: its memberships, `Flow: <name>`, and one more level of event depth, like the `tasks.*` steps. A call a flow makes over HTTP (`action.http`) with a token is that token's account and is not tracked as the flow.

A flow creates at most `flowTasksPerRun` (100) tasks in a run and `flowTasksPerHour` (1,000) in an hour (0 = no limit); the next `tasks.create` fails with `limit_reached`. A retried step makes its task once (`sourceRef` `<runId>:<nodeId>:<visit>`).

## Not in this version

Per-person notification preferences (the server has none yet) and translated notification texts come in later versions. Attachments, time tracking, sprints and custom fields are not planned here.

# Docker overview: stats history and events summary (contract)

Shared by the Node, Python and .NET docker plugins and by the Console (qodalis-console#99). The three servers must
give the same answers for the vectors in this folder (`history-vectors.json`, `events-vectors.json`), compared as
parsed JSON. Node writes the vectors; the Python and .NET ports copy this folder unchanged.

## 1. Settings

Two new plugin settings (same place, labels and validation style as `timeoutSeconds`):

| key | type | default | range | meaning |
|---|---|---|---|---|
| `statsIntervalSeconds` | number | 30 | 0-3600 | Seconds between two samples of the running containers. 0 turns the sampler off. 1-4 are used as 5. |
| `statsHistoryHours` | number | 24 | 1-168 | How long samples and event counts are kept. |

A change of either setting restarts the sampler with an empty buffer.

## 2. Sampler

In memory only (no persistence in this version); one buffer per host of the plugin (`endpoint` and `hosts`).
It starts with the plugin and stops when the server shuts down; its timers never keep the process alive.

Every `statsIntervalSeconds`, per host, one **tick** at time `t` (the service clock, whole epoch seconds):

1. List the containers (`GET /containers/json`, running only). Hidden containers (`hide`, `qodalis.hidden`) are
   never sampled or counted, exactly as the other read routes hide them.
2. For each running container (at most `STATS_AT_A_TIME` at once) take **one** engine sample
   (`GET /containers/{id}/stats?stream=0&one-shot=1`) and compute the stats with the existing `mapStats`, using the
   container's raw sample of the **previous tick** as `first` and this one as `second`. A container without a
   previous sample gets no point in this tick (its sample is only remembered). The remembered sample of a container
   that is not running in this tick is dropped.
3. Record the tick's points (section 3), then compact and drop old data (section 3).
4. Read the engine's events of the seconds after the previous read up to `t - 1` (`GET /events?since=<previous until + 1>&until=<t - 1>`;
   the first tick reads `since = t - statsHistoryHours * 3600`) and count them (section 5). The tick's own second is
   read by the next tick, so no event is lost or counted twice. The read is skipped when `until < since`; a failed read
   leaves `since` where it was, and does not fail the tick.

A failing tick (host unreachable, timeout) records nothing and never throws out of the timer. After 3 failed ticks
in a row the host is tried only once every `max(statsIntervalSeconds, 300)` seconds, until a tick succeeds.
A tick that is still running when the next one is due makes that next one skip.

## 3. The history buffer (pure, testable without an engine)

A point is the array `[t, cpuPercent, memBytes, memLimit, netRx, netTx, blkRead, blkWrite]`:
`t` in whole epoch seconds; `cpuPercent`, `memoryBytes`, `memoryLimitBytes`, `netRxBytes`, `netTxBytes`,
`blockReadBytes`, `blockWriteBytes` of `mapStats` (the network and block values are the engine's running totals,
not rates).

A series is `{ id, name, points }`, one per container id; `name` is the name seen last. At most 500 series per
host: a container beyond that is not tracked.

**Folding** points into a bucket (used by compaction and by the query): `t` = the bucket start; `cpuPercent` = the
mean, rounded to 2 decimals half up (`floor(x * 100 + 0.5) / 100`); `memBytes` = the mean, rounded half up to a
whole number (`floor(x + 0.5)`); `memLimit`, `netRx`, `netTx`, `blkRead`, `blkWrite` = the values of the point with
the highest `t`.

**Compaction**, after every tick, with `now` = the tick's `t`: a 300-second bucket (`start = floor(t / 300) * 300`)
is folded into one point when `start + 300 <= now - 3600` and it still holds raw points. Only whole buckets are
folded, once, so a folded point is never folded with later raw points. Points with
`t < now - statsHistoryHours * 3600` are dropped; a series left without points is removed.

## 4. `GET /api/v1/qcli/docker/stats/history`

Permission `docker:read`; the same host parameter, sign-in rule and error shape as `GET /stats`.

| query | meaning |
|---|---|
| `host` | The host, as everywhere. |
| `ids` | Comma-separated container references (at most `MAX_STATS_IDS`, else 400 as `/stats`). A reference matches a series by exact id, by id prefix of 12 or more characters, or by exact name; a reference that matches nothing is ignored. Absent: every series. |
| `from`, `to` | Whole epoch seconds. `to` defaults to now, `from` to `to - 3600`. 400 `from must be before to` when `from >= to`; a `from` older than the kept history is raised to `now - statsHistoryHours * 3600`. A value that is not a whole number: 400 `<name> must be a whole number of seconds`. Order: parse `from`, `to`, `step` (400s), check `from >= to`, then raise `from` to the kept history (so the answer can have `from > to`, with no points, when `to` is older than the history). |
| `step` | Whole seconds, 1-86400 (else 400 `step must be a whole number of seconds from 1 to 86400`). Absent: the first of `[effective interval, 60, 120, 300, 600, 900, 1800, 3600]` (the effective interval is 5 for 1-4, and 30 is used when the sampler is off) for which `(to - from) / step <= 240`, else 3600. |

Answer:

```json
{
  "host": "local",
  "enabled": true,
  "intervalSeconds": 30,
  "from": 1796379300,
  "to": 1796382900,
  "step": 30,
  "series": [{ "id": "…", "name": "web", "points": [[1796379300, 1.25, 52428800, 1073741824, 1200, 800, 4096, 0]] }],
  "totals": [[1796379300, 3.5, 157286400, 0, 3600, 2400, 8192, 0]]
}
```

- Stored points with `from <= t <= to` are folded (section 3) into buckets `start = floor(t / step) * step`. A bucket
  without points is left out (no nulls). Points are in ascending `t`.
- `series`: the matching series that have at least one point in the range, sorted by `name` (then `id`).
- `totals`: per bucket, over **every** series of the host (whatever `ids` says): the sum of the series' folded
  `cpuPercent` (rounded to 2 decimals half up), `memBytes`, `netRx`, `netTx`, `blkRead`, `blkWrite`; `memLimit` is
  always 0 (the host's memory is in `/info`).
- `enabled` is false and `series`, `totals` are empty when `statsIntervalSeconds` is 0; `intervalSeconds` is the
  effective interval (0 when off, 5 for 1-4).

## 5. Event counts and `GET /api/v1/qcli/docker/events/summary`

The counter keeps, per host and per hour (`hour = floor(time / 3600) * 3600`, UTC), the number of **container**
events per action, and per container the same counts. Only these actions are counted, by the event's action text:

| counted as | the event's action |
|---|---|
| `start`, `stop`, `die`, `restart` | exactly that word |
| `oom` | `oom` |
| `health_status` | starts with `health_status` (e.g. `health_status: unhealthy`) |

Events of hidden containers and events that are not of type `container` are ignored. Hours older than
`statsHistoryHours` are dropped.

`GET /events/summary?host=&hours=24`: permission `docker:read`. `hours` is a whole number from 1 to
`statsHistoryHours` (default 24, or `statsHistoryHours` when that is lower); else 400
`hours must be a whole number from 1 to <statsHistoryHours>`.

```json
{
  "host": "local",
  "hours": 24,
  "from": 1796299200,
  "to": 1796385600,
  "step": 3600,
  "actions": ["start", "stop", "die", "oom", "restart", "health_status"],
  "buckets": [{ "t": 1796299200, "start": 0, "stop": 0, "die": 0, "oom": 0, "restart": 0, "health_status": 0 }],
  "containers": [{ "id": "…", "name": "scheduler", "start": 3, "stop": 0, "die": 3, "oom": 1, "restart": 0, "health_status": 2 }]
}
```

- `buckets`: exactly `hours` entries, oldest first, the last one the current hour (`floor(now / 3600) * 3600`);
  hours without events are present with zeros. `from` is the first bucket's `t`, `to` the end of the last bucket.
- `containers`: the containers with at least one counted event in those hours, their counts summed over the hours,
  sorted by `oom` descending, then `die`, then `restart`, then `name`; at most 20. `name` is the event's
  `attributes.name` seen last.
- When the sampler is off (`statsIntervalSeconds` 0) the route counts on demand: it reads the engine's events of
  the last `hours` hours (at most 24; a larger `hours` is 400 as above with 24 as the limit) and counts them with
  the same rules.

## 6. Vectors

`history-vectors.json`: an array of
`{ name, intervalSeconds, historyHours, ticks: [{ t, stats: [{ id, name, cpuPercent, memoryBytes, memoryLimitBytes, netRxBytes, netTxBytes, blockReadBytes, blockWriteBytes }] }], now, query: { ids?, from?, to?, step? }, expected }`; `ids` is an array of strings (the route splits its comma list), `from`, `to` and `step` are numbers or strings (a non-integer number gives the same 400 as a bad string).
A port feeds the ticks in order to its buffer (recording, then compacting with `now` = the tick's `t`), then answers
the query with the clock at `now`; `expected` is the answer without `host`. Cases to cover: the default step; an
explicit step that folds several points; compaction past one hour (with a bucket that straddles the boundary and
stays raw); points dropped past `historyHours`; `ids` by id, 12-character prefix, name and an unknown reference;
totals over series that `ids` leaves out; a container that appears and disappears; rounding (a mean ending in
exactly half a unit); the sampler off; and the 400 answers (`expected` is then `{ "status": 400, "error": "…" }`).

`events-vectors.json`: an array of
`{ name, historyHours, hidden: [ids], events: [{ time, type, action, id, attributes }], now, hours, expected }`,
`time` in epoch seconds, `expected` without `host`. Cases: every counted action; `health_status: healthy` and
`: unhealthy`; an event of another type; an uncounted action (`create`, `exec_start: sh`); a hidden container; an
event exactly on an hour boundary; an event older than `hours`; more than 20 containers; the sort order with ties;
the 400 answer.

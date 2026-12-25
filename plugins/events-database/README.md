# qodalis-cli-server-plugin-events-database

The server's events over a database: every copy of the server sees the others' events (broadcast), and a **group** of copies acts once
on each event, with retries and dead letters that survive a restart. Storage is the [databases plugin](../databases/README.md)'s
database (SQLite, PostgreSQL, MySQL, SQL Server). Without that plugin, or without the named database, the plugin needs configuration
and the server stays on the memory transport.

```python
builder.add_plugin(databases_plugin_entry, {"configure": lambda b: b.add_database("main", connection=connection)})
builder.add_plugin(events_database_plugin_entry, {"database": "main"})   # QCLI_EVENTS_TRANSPORT=database makes the server fail the start without it
```

| Setting | Default | |
|---|---|---|
| `database` | `main` | the databases plugin's database that keeps the events |
| `pollMs` | 1000 | how often a copy looks for events to deliver (a publish in the same process is delivered at once) |
| `retentionHours` | 72 | events older than this that no group still has to deliver are deleted hourly |

## Tables (migration source `qcli-events`)

`QcliEvents` (the event), `QcliEventGroups` (`Name`, `Pattern`, `Source`, `Kind` = `group` or `instance`, `MaxAttempts`, `SeenAt`,
`DeliveredAt`), `QcliEventDeliveries` (one per event and group: `Status` `pending` or `dead`, `Attempts`, `AvailableAt`, `ClaimToken`,
`LeaseUntil`, `Error`, `FailedAt`). The prefix and schema are the databases plugin's.

- **Publish**: one transaction inserts the event and a delivery for every group whose pattern matches (and for every other live copy);
  an event id that exists is skipped; an event nobody takes is not stored. What arrives together is one transaction (at most 100 events).
- **Broadcast**: each copy registers the group `instance.<instance id>` and consumes it. A copy shows it is alive every 20 s; instance
  groups not seen for 2 minutes are removed with their deliveries. A copy that another copy removed registers again at its next heartbeat.
- **Consume**: every copy polls the groups it subscribes: a conditional update takes up to 200 deliveries under a lease of 120 s, at most
  `parallel` (default 10) run at once per group. A claim counts as an attempt, so a copy that dies mid-handler ends dead-lettered after
  `max_attempts`. Success deletes the delivery; failure retries after 5 s, 30 s, 3 min, 18 min, 18 min; then it is **dead** and kept with
  its event. Replay puts a dead delivery back to `pending`, discard deletes it.
- **Stats**: counts by group and status; `instances` is the number of live copies.

The events API and commands (`events transport`, `events dead-letters`, `events replay`, `events discard`) work as on the memory transport.

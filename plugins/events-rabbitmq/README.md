# qodalis-cli-server-plugin-events-rabbitmq

The server's events over RabbitMQ: every copy of the server sees the others' events (broadcast), and a **group** of copies acts once
on each event, with retry queues and dead letters kept in the broker. Messages are CloudEvents 1.0 documents **signed** with an
HMAC, so a copy never acts on a message it did not get from a copy of the server. Without the broker url and a secret of at least 32
characters the plugin needs configuration and the server stays on the memory transport.

```python
builder.add_plugin(events_rabbitmq_plugin_entry, {"url": "amqp://user:password@host:5672", "secret": os.environ["QCLI_EVENTS_SECRET"]})
# QCLI_EVENTS_TRANSPORT=rabbitmq makes the server fail the start without the plugin
```

| Setting | Default | |
|---|---|---|
| `url` (secret) | `QCLI_RABBITMQ_URL` | `amqp://` or `amqps://` |
| `secret` (secret) | `QCLI_EVENTS_SECRET` | signs every message (HMAC-SHA256); at least 32 characters, the same on every copy |
| `exchange` | `qcli.events.<id>` (the deployment id is `default` when not set) | the topic exchange, and the prefix of the queues |
| `prefetch` | 10 | deliveries of a group one copy handles at once when the group sets no `parallel` |

**Every deployment that shares a broker with another needs its own `deployment_id`** (option of `create_cli_server` or `QCLI_DEPLOYMENT_ID`; letters,
digits, `-` and `_`, at most 32), which becomes part of the default exchange: staging and production on one broker would otherwise share queues
and act on each other's events (the signing secret keeps a message from another secret out, but not the queues).

## Topology (all durable except the instance queue)

- Topic exchange `<exchange>`; routing key of an event: its type with `:` replaced by `.`. A group's queue `<exchange>.<group>` is bound by
  its pattern (`*` is `#`, `ns:*` is `ns.#`); a consumer checks each message against the pattern and drops what does not match.
- Retry queues `<exchange>.<group>.retry.5s`, `.30s`, `.3m`, `.18m` (message TTL, dead-lettering back to the group queue) and the dead
  queue `<exchange>.<group>.dead`. A failed delivery is acknowledged and republished with confirm to the retry queue of its attempt, or to
  the dead queue after `max_attempts`, with the headers `x-qcli-attempts`, `x-qcli-error`, `x-qcli-failed-at`.
- Broadcast: an exclusive auto-delete queue `<exchange>.instance.<instance id>` bound with `#`; messages of the copy itself are dropped.
- **Batch groups** (`subscribe_batch`) consume with a prefetch of `max_batch`; the handler gets what is ready, one call at a time, and a
  failing call sends every event of it to its retry queue.
- Messages: persistent, `message_id` = event id, `app_id` = instance id, `application/cloudevents+json`, header `x-qcli-signature`.
  A bad signature or a body that is no CloudEvents document goes to the group's dead queue (`bad signature`, `not a CloudEvents message`);
  a broadcast message with a bad signature is dropped and counted.
- A message is decoded strictly (a `time`, a source that starts with `qcli/`, a whole `qclihops`); a signed **broadcast** older than 5 minutes (its signed
  `time`) is dropped and counted, so a captured message cannot be replayed later. `stop` waits up to 10 s for running handlers.
- Publishing waits for the broker's confirm (10 s at most). The connection is a robust one (`aio-pika`): it reconnects and declares its topology
  again; while it is down `publish` raises and the health entry `events` is failing.
- Dead letters: the first 200 can be listed; replay republishes to the group queue with no attempts, discard acknowledges. Stats list the
  groups this copy subscribes (a broker cannot list the others without its management API).

Tests need a broker: `docker run --rm -d -p 55674:5672 rabbitmq:4` and `QCLI_TEST_RABBITMQ=amqp://guest:guest@localhost:55674 pytest tests/test_events_rabbitmq.py`.

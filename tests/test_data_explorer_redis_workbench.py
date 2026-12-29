"""The Redis provider of the data explorer workbench, on a fake client: the command line and allow-list, reply shapes, the
listing by ``SCAN`` with its cursor, browsing a key by type, describe and count, bytes that are not text, and the cancel that
drops the connection.  The same behaviour against a real server is in ``tests/integration/test_data_explorer_real_redis.py``."""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugins", "data-explorer-redis"))

import qodalis_server_data_explorer_redis.redis_provider as rp  # noqa: E402
from qodalis_server_data_explorer_redis.redis_support import (  # noqa: E402
    command_refusal,
    decode_reply,
    list_pattern,
    next_stream_id,
    normalize_result,
    parse_command_args,
    score_of,
    stream_rows,
)
from qodalis_server_abstractions import (  # noqa: E402
    DataExplorerBrowseRequest,
    DataExplorerExecutionContext,
    DataExplorerLanguage,
    DataExplorerObject,
    DataExplorerObjectsRequest,
    DataExplorerOperationContext,
    DataExplorerProviderOptions,
)


def options(**changes: Any) -> DataExplorerProviderOptions:
    values: dict[str, Any] = {"name": "rd", "description": "d", "language": DataExplorerLanguage.REDIS, "read_only": True}
    values.update(changes)
    return DataExplorerProviderOptions(**values)


def context(query: str, signal: Any = None, max_rows: int | None = 1000) -> DataExplorerExecutionContext:
    return DataExplorerExecutionContext(query=query, parameters={}, options=options(), signal=signal, max_rows=max_rows)


def operation(signal: Any = None) -> DataExplorerOperationContext:
    return DataExplorerOperationContext(options=options(), max_rows=1000, signal=signal)


class FakePipeline:
    def __init__(self, client: "FakeRedis") -> None:
        self.client, self.commands = client, []

    def execute_command(self, *args: Any) -> "FakePipeline":
        self.commands.append(args)
        return self

    async def execute(self, raise_on_error: bool = True) -> list[Any]:
        self.client.pipelines.append(list(self.commands))
        return [self.client.answer(c) for c in self.commands]


class FakeRedis:
    """Answers commands from ``replies`` (the command's words, joined, to a reply or a function of the arguments)."""

    instances: list["FakeRedis"] = []
    replies: dict[str, Any] = {}
    hang: asyncio.Event | None = None

    def __init__(self, url: str, **kwargs: Any) -> None:
        self.url, self.kwargs = url, kwargs
        self.sent: list[tuple[Any, ...]] = []
        self.pipelines: list[list[tuple[Any, ...]]] = []
        self.response_callbacks: dict[str, Any] = {"HGETALL": lambda r: r}
        self.disconnected = False
        self.closed = False
        self.connection_pool = self
        FakeRedis.instances.append(self)

    async def disconnect(self) -> None:
        self.disconnected = True

    async def aclose(self) -> None:
        self.closed = True

    def answer(self, command: tuple[Any, ...]) -> Any:
        key = " ".join(str(c) for c in command)
        for pattern, reply in FakeRedis.replies.items():
            if key.startswith(pattern):
                return reply(command) if callable(reply) else reply
        return None

    async def execute_command(self, *args: Any) -> Any:
        self.sent.append(args)
        if FakeRedis.hang is not None:
            FakeRedis.hang.set()
            await asyncio.sleep(60)
        reply = self.answer(args)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        return FakePipeline(self)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> list[FakeRedis]:
    FakeRedis.instances = []
    FakeRedis.replies = {}
    FakeRedis.hang = None
    monkeypatch.setattr(rp.aioredis, "from_url", lambda url, **kwargs: FakeRedis(url, **kwargs))
    return FakeRedis.instances


class TestCommandLine:
    def test_words_quotes_and_any_whitespace(self) -> None:
        assert parse_command_args('SET "my key" \'a b\'') == ["SET", "my key", "a b"]
        assert parse_command_args("GET\tk\nx") == ["GET", "k", "x"]
        assert parse_command_args("   ") == []

    def test_refuses_the_commands_that_act_on_the_whole_server_or_run_code(self) -> None:
        for command in ("FLUSHALL", "FLUSHDB", "CONFIG", "DEBUG", "SHUTDOWN", "EVAL", "EVALSHA", "SCRIPT", "MODULE", "REPLICAOF", "SLAVEOF", "MIGRATE"):
            assert command_refusal(command, []) == f"Command '{command}' is not allowed: it acts on the whole server or runs code"

    def test_allows_the_writes_the_dotnet_provider_allowed_before_and_refuses_select(self) -> None:
        for command in ("HMSET", "LPOP", "RPOP", "SREM", "ZREM", "APPEND", "INCRBY", "DECRBY"):
            assert command_refusal(command, ["k"]) is None, command
        assert (command_refusal("SELECT", ["1"]) or "").startswith("Command 'SELECT' is not allowed")

    def test_classifies_the_newly_allowed_writes_as_writes_for_a_read_only_source(self) -> None:
        from qodalis_server_data_explorer.policy.redis_policy import redis_read_only_error

        for query in ("HMSET h f v", "LPOP l", "RPOP l", "SREM s a", "ZREM z a", "APPEND k v", "INCRBY n 5", "DECRBY n 5"):
            assert (redis_read_only_error(query) or "").startswith("Read-only source"), query

    def test_an_unknown_command_lists_the_allowed_ones_and_only_reading_subcommands_run(self) -> None:
        assert (command_refusal("NOPE", []) or "").startswith("Command 'NOPE' is not allowed. Allowed commands: GET, SET, SETEX, PSETEX, SETNX, MGET")
        assert command_refusal("OBJECT", ["ENCODING", "k"]) is None
        assert command_refusal("OBJECT", ["FREQ", "k"]) is None
        assert command_refusal("OBJECT", ["help"]) == "Command 'OBJECT HELP' is not allowed. Allowed: OBJECT ENCODING, OBJECT IDLETIME, OBJECT REFCOUNT, OBJECT FREQ"
        assert command_refusal("MEMORY", []) == "Command 'MEMORY' is not allowed. Allowed: MEMORY USAGE"
        assert command_refusal("KEYS", []) == "Command 'KEYS' needs a pattern argument"
        assert command_refusal("KEYS", ["a*"]) is None

    def test_the_listing_pattern_escapes_plain_text_and_keeps_a_glob(self) -> None:
        assert list_pattern(None) == "*" and list_pattern("  ") == "*"
        assert list_pattern("user") == "*user*"
        assert list_pattern("a[b") == "a[b"
        assert list_pattern("a\\b") == "*a\\\\b*"
        assert list_pattern("user:*") == "user:*"

    def test_the_next_stream_id(self) -> None:
        assert next_stream_id("1-5") == "1-6" and next_stream_id("7") == "7-1"


class TestReplies:
    def test_bytes_that_are_text_become_text_and_the_rest_stays_bytes(self) -> None:
        assert decode_reply([b"a", [b"\xff\xfe", 5, None], {b"k": b"v"}]) == ["a", [b"\xff\xfe", 5, None], {"k": "v"}]
        assert decode_reply("zażółć 日本語 🙂".encode()) == "zażółć 日本語 🙂"

    def test_scores_are_numbers_when_they_read_back_the_same(self) -> None:
        assert score_of("10") == 10 and score_of("7.5") == 7.5 and score_of("inf") == "inf" and score_of("0.30000000000000004") == 0.30000000000000004
        assert score_of("1e400") == "1e400" and score_of("007") == "007"

    def test_shapes_by_command(self) -> None:
        assert normalize_result("GET", ["greeting"], "hi") == (["key", "value"], [["greeting", "hi"]])
        assert normalize_result("ZRANGE", ["s", "0", "-1", "WITHSCORES"], ["a", "10", "b", "2.5"]) == (["member", "score"], [["a", 10], ["b", 2.5]])
        assert normalize_result("ZRANGE", ["s", "0", "-1"], ["a"]) == (["member"], [["a"]])
        assert normalize_result("HGETALL", ["h"], ["f", "v"]) == (["field", "value"], [["f", "v"]])
        assert normalize_result("HMGET", ["h", "a", "b"], ["1", None]) == (["field", "value"], [["a", "1"], ["b", None]])
        assert normalize_result("SCAN", ["0"], ["5", ["k1", "k2"]]) == (["cursor", "key"], [["5", ""], ["", "k1"], ["", "k2"]])
        assert normalize_result("HSCAN", ["h", "0", "NOVALUES"], ["0", ["f"]]) == (["cursor", "field"], [["0", ""], ["", "f"]])
        assert normalize_result("INFO", [], "# Server\r\nredis_version:7.4.1\r\n\r\nx:y:z\r\n") == (["property", "value"], [["redis_version", "7.4.1"], ["x", "y:z"]])
        assert normalize_result("DBSIZE", [], 3) == (["property", "value"], [["dbsize", 3]])
        assert normalize_result("MGET", ["a", "b"], ["1", None]) == (["key", "value"], [["a", "1"], ["b", None]])

    def test_a_stream_is_a_row_per_field_and_an_entry_without_fields_one_row(self) -> None:
        assert stream_rows([["1-0", ["a", "1", "b", "2"]], ["2-0", []]]) == [["1-0", "a", "1"], ["1-0", "b", "2"], ["2-0", None, None]]


class TestConnection:
    async def test_reads_resp2_replies_exactly_as_redis_sends_them(self, redis: list[FakeRedis]) -> None:
        # RESP3 (the newer clients' default) and the client's own reply conversions answer other shapes (a dict for HGETALL, an
        # int cursor for SCAN, floats for scores) than the ones the provider shapes
        FakeRedis.replies = {"GET k": b"v"}
        await rp.RedisDataExplorerProvider("redis://x").execute_async(context("GET k"))
        client = redis[0]
        assert (client.kwargs["decode_responses"], client.kwargs["protocol"]) == (False, 2)
        # no retry: a Redis that is down fails the call once
        assert client.kwargs["retry"].get_retries() == 0
        assert client.response_callbacks == {} and client.disconnected and client.closed

    async def test_one_command_goes_as_an_argument_list_never_one_text(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"SET": "OK"}
        result = await rp.RedisDataExplorerProvider("redis://x").execute_async(context('SET "my key" "hello world"'))
        assert redis[0].sent == [("SET", "my key", "hello world")] and result.success

    async def test_a_refused_command_never_reaches_the_server(self, redis: list[FakeRedis]) -> None:
        result = await rp.RedisDataExplorerProvider("redis://x").execute_async(context("FLUSHALL"))
        assert result.success is False and "acts on the whole server" in (result.error or "") and redis == []

    async def test_an_integer_reply_past_2_53_stays_exact(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"INCR": 9007199254740993}
        result = await rp.RedisDataExplorerProvider("redis://x").execute_async(context("INCR n"))
        assert result.rows == [["n", 9007199254740993]]

    async def test_a_long_reply_is_cut_at_the_cap(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"LLEN": 10, "LRANGE": lambda c: [f"i{n}" for n in range(int(c[2]), int(c[3]) + 1)]}
        result = await rp.RedisDataExplorerProvider("redis://x").execute_async(context("LRANGE l 0 -1", max_rows=4))
        assert result.row_count == 4 and result.truncated is True
        # the range was clamped to the cap plus one: the server never builds the rest
        assert ("LRANGE", "l", "0", "4") in redis[0].sent

    async def test_the_error_of_the_server_is_the_error_of_the_result(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"INCR": RuntimeError("ERR value is not an integer or out of range")}
        result = await rp.RedisDataExplorerProvider("redis://x").execute_async(context("INCR s"))
        assert result.success is False and result.error == "ERR value is not an integer or out of range"


class TestCancel:
    async def test_a_cancel_drops_the_connection_and_ends_the_call(self, redis: list[FakeRedis]) -> None:
        hang = asyncio.Event()
        FakeRedis.hang = hang
        signal = asyncio.Event()
        task = asyncio.ensure_future(rp.RedisDataExplorerProvider("redis://x").execute_async(context("TTL k", signal=signal)))
        await hang.wait()
        signal.set()
        with pytest.raises(rp.OperationCancelled):
            await task
        assert redis[0].disconnected

    async def test_an_already_set_signal_opens_no_connection(self, redis: list[FakeRedis]) -> None:
        signal = asyncio.Event()
        signal.set()
        with pytest.raises(rp.OperationCancelled):
            await rp.RedisDataExplorerProvider("redis://x").execute_async(context("GET k", signal=signal))
        assert redis == []


class TestObjects:
    async def test_lists_keys_by_scan_with_the_type_in_one_pipeline_of_argument_lists(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"SCAN 0": [b"0", [b"a", b"b", b"a"]], "TYPE a": b"string", "TYPE b": b"hash"}
        page = await rp.RedisDataExplorerProvider("redis://x").list_objects_async(DataExplorerObjectsRequest(size=10, q="a"), operation())
        assert redis[0].sent == [("SCAN", "0", "MATCH", "*a*", "COUNT", "200")]
        assert redis[0].pipelines == [[("TYPE", "a"), ("TYPE", "b")]]
        assert [(o.name, o.subtype) for o in page.items] == [("a", "string"), ("b", "hash")] and page.next_cursor is None

    async def test_a_page_never_holds_more_than_size_and_the_cursor_remembers_how_many_were_shown(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"SCAN 0": [b"0", [f"k{n}".encode() for n in range(5)]], "TYPE": b"string"}
        provider = rp.RedisDataExplorerProvider("redis://x")
        first = await provider.list_objects_async(DataExplorerObjectsRequest(size=2), operation())
        assert [o.name for o in first.items] == ["k0", "k1"] and first.next_cursor == "0:2"
        second = await provider.list_objects_async(DataExplorerObjectsRequest(size=2, cursor=first.next_cursor), operation())
        assert [o.name for o in second.items] == ["k2", "k3"] and second.next_cursor == "0:4"
        last = await provider.list_objects_async(DataExplorerObjectsRequest(size=2, cursor=second.next_cursor), operation())
        assert [o.name for o in last.items] == ["k4"] and last.next_cursor is None

    async def test_a_sparse_match_continues_from_the_scan_cursor(self, redis: list[FakeRedis]) -> None:
        replies = iter([[b"17", []], [b"0", [b"only"]]])
        FakeRedis.replies = {"SCAN": lambda _c: next(replies), "TYPE": b"set"}
        page = await rp.RedisDataExplorerProvider("redis://x").list_objects_async(DataExplorerObjectsRequest(size=5), operation())
        assert [o.name for o in page.items] == ["only"] and page.next_cursor is None
        assert [c[1] for c in redis[0].sent] == ["0", "17"]

    async def test_a_cursor_that_is_not_one_is_refused(self, redis: list[FakeRedis]) -> None:
        with pytest.raises(ValueError, match="cursor is not valid"):
            await rp.RedisDataExplorerProvider("redis://x").list_objects_async(DataExplorerObjectsRequest(cursor="0; FLUSHALL"), operation())

    async def test_resolves_a_key_by_type_and_a_missing_key_to_nothing(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"TYPE here": b"list", "TYPE gone": b"none"}
        provider = rp.RedisDataExplorerProvider("redis://x")
        found = await provider.resolve_object_async("here", operation())
        assert found is not None and (found.type, found.subtype) == ("key", "list")
        assert await provider.resolve_object_async("gone", operation()) is None
        assert await provider.resolve_object_async("", operation()) is None

    async def test_describes_a_key_with_ttl_encoding_memory_and_length_and_leaves_out_what_fails(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"TYPE": b"hash", "TTL": 120, "PTTL": 120000, "OBJECT ENCODING": b"listpack", "MEMORY USAGE": RuntimeError("disabled"), "HLEN": 3}
        details = await rp.RedisDataExplorerProvider("redis://x").describe_object_async(DataExplorerObject(name="h", label="h", type="key"), operation())
        assert [(p.name, p.value) for p in details.properties] == [("type", "hash"), ("ttl", "120 s"), ("encoding", "listpack"), ("length", "3")]
        assert [f.name for f in details.fields] == ["field", "value"]

    async def test_a_key_with_no_expiry_and_one_that_is_gone(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"TYPE": b"string", "TTL": -1, "PTTL": -1, "STRLEN": 11}
        provider = rp.RedisDataExplorerProvider("redis://x")
        details = await provider.describe_object_async(DataExplorerObject(name="k", label="k", type="key", subtype="string"), operation())
        assert ("ttl", "no expiry") in [(p.name, p.value) for p in details.properties]
        FakeRedis.replies = {"TYPE": b"none"}
        with pytest.raises(ValueError, match="does not exist"):
            await provider.describe_object_async(DataExplorerObject(name="k", label="k", type="key", subtype="string"), operation())


class TestBrowse:
    async def test_a_list_is_read_by_offset_with_one_item_more_to_know_whether_there_is_a_next_page(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"LRANGE l 0 2": [b"a", b"b", b"c"], "LRANGE l 2 4": [b"c", b"d"]}
        provider = rp.RedisDataExplorerProvider("redis://x")
        obj = DataExplorerObject(name="l", label="l", type="key", subtype="list")
        first = await provider.browse_object_async(obj, DataExplorerBrowseRequest(object="l", size=2), None, operation())
        assert first.rows == [[0, "a"], [1, "b"]] and first.next_cursor == "2"
        last = await provider.browse_object_async(obj, DataExplorerBrowseRequest(object="l", size=2, cursor="2"), None, operation())
        assert last.rows == [[2, "c"], [3, "d"]] and last.next_cursor is None

    async def test_a_hash_scan_and_a_field_selection(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"HSCAN h 0": [b"9", [b"f1", b"v1", b"f2", b"v2"]]}
        obj = DataExplorerObject(name="h", label="h", type="key", subtype="hash")
        result = await rp.RedisDataExplorerProvider("redis://x").browse_object_async(obj, DataExplorerBrowseRequest(object="h", size=2), ["value"], operation())
        assert result.columns == ["value"] and result.rows == [["v1"], ["v2"]] and result.next_cursor == "9"
        assert redis[0].sent == [("HSCAN", "h", "0", "COUNT", "2")]

    async def test_a_stream_continues_after_the_last_id_and_an_old_server_gets_the_incremented_one(self, redis: list[FakeRedis]) -> None:
        entries = [[b"1-0", [b"a", b"1"]], [b"2-0", [b"a", b"2"]], [b"3-0", [b"a", b"3"]]]

        def xrange(command: tuple[Any, ...]) -> Any:
            if str(command[2]).startswith("("):
                raise RuntimeError("ERR Invalid stream ID specified as stream command argument")
            return entries if command[2] == "-" else entries[1:]

        FakeRedis.replies = {"XRANGE": xrange}
        obj = DataExplorerObject(name="s", label="s", type="key", subtype="stream")
        provider = rp.RedisDataExplorerProvider("redis://x")
        first = await provider.browse_object_async(obj, DataExplorerBrowseRequest(object="s", size=2), None, operation())
        assert first.next_cursor == "(2-0" and first.rows == [["1-0", "a", "1"], ["2-0", "a", "2"]]
        second = await provider.browse_object_async(obj, DataExplorerBrowseRequest(object="s", size=2, cursor="(1-0"), None, operation())
        assert [r[0] for r in second.rows] == ["2-0", "3-0"] and ("XRANGE", "s", "1-1", "+", "COUNT", "3") in redis[1].sent

    async def test_a_string_is_one_row_and_a_key_that_is_gone_is_an_error(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"GETRANGE": b"hello", "STRLEN": 5}
        provider = rp.RedisDataExplorerProvider("redis://x")
        result = await provider.browse_object_async(DataExplorerObject(name="k", label="k", type="key", subtype="string"), DataExplorerBrowseRequest(object="k"), None, operation())
        assert result.rows == [["hello"]] and result.truncated is False
        with pytest.raises(ValueError, match="does not exist"):
            await provider.browse_object_async(DataExplorerObject(name="k", label="k", type="key", subtype="none"), DataExplorerBrowseRequest(object="k"), None, operation())

    async def test_counts_by_type_and_never_as_an_estimate(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"ZCARD": 1200}
        count = await rp.RedisDataExplorerProvider("redis://x").count_object_async(DataExplorerObject(name="z", label="z", type="key", subtype="zset"), operation())
        assert count == (1200, False)

    async def test_counts_a_string_as_one_row_and_asks_redis_nothing(self, redis: list[FakeRedis]) -> None:
        FakeRedis.replies = {"STRLEN": 5}
        count = await rp.RedisDataExplorerProvider("redis://x").count_object_async(DataExplorerObject(name="greeting", label="greeting", type="key", subtype="string"), operation())
        assert count == (1, False)
        assert not any(c[0] == "STRLEN" for f in redis for c in f.sent)

    def test_the_capabilities_are_cursor_browse_without_sort_and_cancel_by_request(self) -> None:
        assert rp.RedisDataExplorerProvider.capabilities == {"browse": "cursor", "browse_sort": False, "cancel": "request", "parameters": False}

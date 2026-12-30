"""The S3 storage's own versions of the new provider members (cases ``s3-*`` of ``plugins/filesystem/CONTRACT.md``), against a fake client."""

from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
from typing import Any

import pytest
from botocore.exceptions import ClientError

from qodalis_server_filesystem import (
    FileStorageConflictError,
    FileStorageExistsError,
    FileStorageNotFoundError,
    WriteCondition,
)
from qodalis_server_filesystem_s3 import S3FileStorageProvider, S3ProviderOptions

MODIFIED = datetime(2026, 1, 1, tzinfo=timezone.utc)


def s3_error(name: str, status: int, operation: str = "PutObject") -> ClientError:
    return ClientError(
        {"Error": {"Code": name, "Message": name}, "ResponseMetadata": {"HTTPStatusCode": status}},
        operation,
    )


class FakeClient:
    """Answers each call from a queue of responses (an exception is raised); records every call as ``(method, kwargs)``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.queue: list[Any] = []

    def _answer(self, method: str, kwargs: dict[str, Any]) -> Any:
        self.calls.append((method, kwargs))
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def head_object(self, **kwargs: Any) -> Any:
        return self._answer("head_object", kwargs)

    def get_object(self, **kwargs: Any) -> Any:
        return self._answer("get_object", kwargs)

    def put_object(self, **kwargs: Any) -> Any:
        if hasattr(kwargs.get("Body"), "read"):
            kwargs = {**kwargs, "_stream_bytes": kwargs["Body"].read()}
            kwargs["Body"].seek(0)
        return self._answer("put_object", kwargs)

    def list_objects_v2(self, **kwargs: Any) -> Any:
        return self._answer("list_objects_v2", kwargs)


def make() -> tuple[S3FileStorageProvider, FakeClient]:
    client = FakeClient()
    return S3FileStorageProvider(S3ProviderOptions(bucket="b", region="us-east-1"), client=client), client


async def test_s3_1_etag_is_the_objects_own_etag_without_quotes_in_etag_stat_and_list() -> None:
    provider, client = make()
    client.queue.append({"ETag": '"abc123-2"', "ContentLength": 5, "LastModified": MODIFIED})
    assert await provider.etag("/a.txt") == "abc123-2"
    assert client.calls[0] == ("head_object", {"Bucket": "b", "Key": "a.txt"})
    client.queue.append({"ETag": '"e1"', "ContentLength": 5, "LastModified": MODIFIED})
    assert (await provider.stat("/a.txt")).etag == "e1"
    client.queue.append(
        {
            "Contents": [{"Key": "a.txt", "Size": 3, "ETag": '"e2"', "LastModified": MODIFIED}],
            "CommonPrefixes": [{"Prefix": "dir/"}],
        }
    )
    entries = await provider.list("/")
    assert next(e for e in entries if e.name == "a.txt").etag == "e2"
    assert next(e for e in entries if e.name == "dir").etag is None
    client.queue.append(s3_error("NotFound", 404, "HeadObject"))
    with pytest.raises(FileStorageNotFoundError):
        await provider.etag("/missing")


async def test_s3_2_read_range_is_a_ranged_get_with_inclusive_bytes_and_answers_the_body() -> None:
    provider, client = make()
    client.queue.append({"Body": BytesIO(b"234")})
    stream = await provider.read_range("/a.txt", 2, 4)
    assert client.calls[0] == ("get_object", {"Bucket": "b", "Key": "a.txt", "Range": "bytes=2-4"})
    assert b"".join([chunk async for chunk in stream]) == b"234"
    client.queue.append(s3_error("NoSuchKey", 404, "GetObject"))
    with pytest.raises(FileStorageNotFoundError):
        await provider.read_range("/x", 0, 1)


async def test_s3_2_read_bytes_is_a_ranged_get_of_the_first_bytes() -> None:
    provider, client = make()
    client.queue.append({"Body": BytesIO(b"abcd")})
    assert await provider.read_bytes("/a.txt", 4) == b"abcd"
    assert client.calls[0][1]["Range"] == "bytes=0-3"
    client.queue.append(s3_error("InvalidRange", 416, "GetObject"))
    assert await provider.read_bytes("/empty", 4) == b""


async def test_s3_3_write_file_if_puts_with_s3s_own_if_match_and_if_none_match_and_answers_the_new_etag() -> None:
    provider, client = make()
    client.queue.append({"ETag": '"new1"'})
    assert await provider.write_file_if("/a.txt", b"x", WriteCondition(if_match="old1")) == "new1"
    method, kwargs = client.calls[0]
    assert method == "put_object" and kwargs["Key"] == "a.txt" and kwargs["IfMatch"] == '"old1"'
    assert "IfNoneMatch" not in kwargs
    client.queue.append({"ETag": '"new2"'})
    await provider.write_file_if("/b.txt", b"x", WriteCondition(if_none_match="*"))
    method, kwargs = client.calls[1]
    assert kwargs["Key"] == "b.txt" and kwargs["IfNoneMatch"] == "*"
    assert "IfMatch" not in kwargs


async def test_s3_4_a_failed_condition_is_exists_or_conflict_with_the_current_etag_and_a_missing_key_is_a_conflict_with_none() -> None:
    provider, client = make()
    client.queue.append(s3_error("PreconditionFailed", 412))
    with pytest.raises(FileStorageExistsError):
        await provider.write_file_if("/a.txt", b"x", WriteCondition(if_none_match="*"))
    client.queue.extend([s3_error("PreconditionFailed", 412), {"ETag": '"current"'}])
    with pytest.raises(FileStorageConflictError) as conflict:
        await provider.write_file_if("/a.txt", b"x", WriteCondition(if_match="stale"))
    assert conflict.value.etag == "current"
    client.queue.append(s3_error("ConditionalRequestConflict", 409))
    client.queue.append(s3_error("NotFound", 404, "HeadObject"))
    with pytest.raises(FileStorageConflictError) as vanished:
        await provider.write_file_if("/a.txt", b"x", WriteCondition(if_match="stale"))
    assert vanished.value.etag is None
    client.queue.append(s3_error("NoSuchKey", 404))
    with pytest.raises(FileStorageConflictError) as gone:
        await provider.write_file_if("/gone", b"x", WriteCondition(if_match="x"))
    assert gone.value.etag is None
    client.queue.append(s3_error("InternalError", 500))
    with pytest.raises(ClientError, match="InternalError"):
        await provider.write_file_if("/a", b"x", WriteCondition(if_match="x"))


async def test_s3_5_write_stream_sends_the_stream_with_its_content_length() -> None:
    provider, client = make()
    client.queue.append({})

    async def body():
        yield b"a"
        yield b"bc"

    await provider.write_stream("/up/a.bin", body(), 3)
    method, kwargs = client.calls[0]
    assert method == "put_object"
    assert kwargs["Bucket"] == "b" and kwargs["Key"] == "up/a.bin" and kwargs["ContentLength"] == 3
    assert kwargs["_stream_bytes"] == b"abc"


class FakeBucket(FakeClient):
    """``files`` keys and ``dirs`` folders at the root; ListObjectsV2 answers ``page_size`` entries per call."""

    def __init__(self, files: int, dirs: int, page_size: int) -> None:
        super().__init__()
        self.all = [(False, f"d{i:03d}") for i in range(dirs)] + [(True, f"f{i:03d}.txt") for i in range(files)]
        self.page_size = page_size
        self.tokens: list[str | None] = []

    def list_objects_v2(self, **kwargs: Any) -> Any:
        token = kwargs.get("ContinuationToken")
        self.tokens.append(token)
        start = int(token) if token else 0
        page = self.all[start : start + self.page_size]
        nxt = str(start + self.page_size) if start + self.page_size < len(self.all) else None
        return {
            "CommonPrefixes": [{"Prefix": f"{name}/"} for is_file, name in page if not is_file],
            "Contents": [
                {"Key": name, "Size": 1, "ETag": f'"e-{name}"', "LastModified": MODIFIED}
                for is_file, name in page
                if is_file
            ],
            "IsTruncated": nxt is not None,
            **({"NextContinuationToken": nxt} if nxt else {}),
        }


async def test_s3_6_list_follows_the_continuation_token_until_the_folder_is_complete() -> None:
    bucket = FakeBucket(files=7, dirs=3, page_size=4)
    entries = await S3FileStorageProvider(S3ProviderOptions(bucket="b"), client=bucket).list("/")
    assert len(entries) == 10
    assert bucket.tokens == [None, "4", "8"]
    assert len({(e.type, e.name) for e in entries}) == 10
    assert [e.name for e in entries if e.type == "directory"] == ["d000", "d001", "d002"]


async def test_s3_6_list_does_not_repeat_a_name_an_s3_page_answers_twice() -> None:
    bucket = FakeBucket(files=2, dirs=1, page_size=1)
    original = bucket.list_objects_v2

    def doubled(**kwargs: Any) -> Any:
        answer = original(**kwargs)
        answer["Contents"] = answer["Contents"] * 2
        answer["CommonPrefixes"] = answer["CommonPrefixes"] * 2
        return answer

    bucket.list_objects_v2 = doubled  # type: ignore[method-assign]
    entries = await S3FileStorageProvider(S3ProviderOptions(bucket="b"), client=bucket).list("/")
    assert sorted(e.name for e in entries) == ["d000", "f000.txt", "f001.txt"]


async def test_s3_6_ls_returns_every_entry_through_the_apis_own_page_and_size_with_total() -> None:
    from .fs_contract_harness import app_for

    bucket = FakeBucket(files=25, dirs=5, page_size=4)  # 30 entries, 8 S3 pages
    provider = S3FileStorageProvider(S3ProviderOptions(bucket="b", region="us-east-1"), client=bucket)
    async with app_for(provider).client() as client:
        first = await client.get("/fs/ls", params={"path": "/", "page": 1, "size": 12})
        assert first.status_code == 200
        assert first.json()["total"] == 30
        assert len(first.json()["items"]) == 12
        # directories first for every sort, then files by name
        assert all(e["type"] == "directory" for e in first.json()["items"][:5])
        names = [e["name"] for e in first.json()["items"]]
        for page in (2, 3):
            res = await client.get("/fs/ls", params={"path": "/", "page": page, "size": 12})
            assert res.status_code == 200
            assert res.json()["total"] == 30
            names.extend(e["name"] for e in res.json()["items"])
        assert len(names) == 30
        assert len(set(names)) == 30
        # without page: every entry too
        every = await client.get("/fs/ls", params={"path": "/"})
        assert len(every.json()["entries"]) == 30

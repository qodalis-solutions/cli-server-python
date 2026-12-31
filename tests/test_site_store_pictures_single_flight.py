"""A store picture that is not kept yet is downloaded once, however many requests ask for it at the same time; later ones are served from the kept copy, and a failed
download is not kept."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from qodalis_server_site.service_base import SYSTEM_CALLER

from .site_theme_store_helpers import HAS_ENGINE_THEMES, NAME, FakeStoreNet, harbor, start_store_site
from .site_themes_helpers import SKIP_WITHOUT_ENGINE

pytestmark = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)

COVER = {"url": "https://cdn.jsdelivr.net/npm/x/cover.png", "bytes": b"\x89PNG\r\n\x1a\n" + bytes([1]) * 40}


class CountingApi:
    """The store client with a download that takes a moment and is counted."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.downloads: list[str] = []
        self.fail = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)

    async def download(self, *args: Any, **kwargs: Any) -> Any:
        self.downloads.append(args[0])
        await asyncio.sleep(0.05)
        if self.fail:
            raise RuntimeError("connection reset")
        return await self.real.download(*args, **kwargs)


def make_env() -> tuple[Any, CountingApi]:
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", cover=COVER, versions=[{"version": "1.0.0", "files": harbor("1.0.0")}])
    env = start_store_site(net)
    counting = CountingApi(env.store._api())
    env.store._api = lambda: counting
    return env, counting


def test_s6_concurrent_requests_for_one_picture_share_one_download_and_the_next_one_is_kept():
    env, counting = make_env()
    try:
        query = {"name": NAME, "version": "1.0.0", "file": "cover"}

        async def many() -> list[Any]:
            return await asyncio.gather(*(env.store.picture(query, SYSTEM_CALLER) for _ in range(12)))

        answers = env.call(many)
        assert len(counting.downloads) == 1
        assert all(a == answers[0] and a[1] == "image/png" for a in answers)
        env.call(lambda: env.store.picture(query, SYSTEM_CALLER))
        assert len(counting.downloads) == 1  # kept
        assert env.store._picture_pending == {}
    finally:
        env.dispose()


def test_s6_a_failed_shared_download_fails_every_waiter_once_and_is_asked_again_later():
    env, counting = make_env()
    try:
        query = {"name": NAME, "version": "1.0.0", "file": "cover"}
        counting.fail = True

        async def many() -> list[Any]:
            return await asyncio.gather(*(env.store.picture(query, SYSTEM_CALLER) for _ in range(5)), return_exceptions=True)

        answers = env.call(many)
        assert len(counting.downloads) == 1 and all(isinstance(a, Exception) for a in answers)
        counting.fail = False
        assert env.call(lambda: env.store.picture(query, SYSTEM_CALLER))[1] == "image/png"
        assert len(counting.downloads) == 2
    finally:
        env.dispose()

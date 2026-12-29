"""The 3.1.0 upgrade of the Redis settings: ``qcli:config:*`` becomes ``qd:config:*`` once, the provider ids ``qcli.secrets`` and ``qcli.data-sources`` with them;
a custom key prefix and a key whose new name exists are left alone."""

from __future__ import annotations

import fnmatch
from typing import Any

from qodalis_server_config_redis import QdRedisConfigStore


class ScanRedis:
    """Keys and the commands the upgrade uses."""

    def __init__(self, keys: dict[str, Any]) -> None:
        self.keys = dict(keys)

    async def scan(self, cursor, match=None, count=None):  # noqa: ANN001, ANN201
        return 0, [k for k in self.keys if fnmatch.fnmatch(k, match or "*")]

    async def renamenx(self, old: str, new: str) -> bool:
        if new in self.keys:
            return False
        self.keys[new] = self.keys.pop(old)
        return True

    async def hgetall(self, key: str):  # noqa: ANN201
        return self.keys.get(key, {})


async def test_old_keys_move_to_the_new_prefix_and_the_provider_ids_follow():
    client = ScanRedis({
        "qcli:config:cors:main": {"version": "2"}, "qcli:config:qcli.secrets:items": {"version": "3"},
        "qcli:config:qcli.data-sources:items": {"version": "1"}, "qcli:cache:app:x": "stays",
    })
    store = QdRedisConfigStore(client=client)
    assert await store.upgrade_old_keys() == 3
    assert sorted(client.keys) == ["qcli:cache:app:x", "qd:config:cors:main", "qd:config:qd.data-sources:items", "qd:config:qd.secrets:items"]
    assert await store.upgrade_old_keys() == 0  # once


async def test_a_key_whose_new_name_exists_is_left_and_a_custom_prefix_is_not_touched():
    client = ScanRedis({"qcli:config:cors:main": {"v": 1}, "qd:config:cors:main": {"v": 2}})
    assert await QdRedisConfigStore(client=client).upgrade_old_keys() == 0
    assert client.keys["qcli:config:cors:main"] == {"v": 1} and client.keys["qd:config:cors:main"] == {"v": 2}
    custom = ScanRedis({"qcli:config:x:y": {}})
    assert await QdRedisConfigStore(client=custom, key_prefix="mine:").upgrade_old_keys() == 0
    assert list(custom.keys) == ["qcli:config:x:y"]

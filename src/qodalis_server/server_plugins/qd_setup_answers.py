"""The answers of the setup wizard kept for server plugins that have not loaded yet, in
``<data dir>/server-plugins/setup-answers.json`` (mode 0600, written atomically), by plugin id, each under its manifest
key.  A secret typed as a value is never in the file: it holds the name of the vault secret ``setup:<id>:<key>``.  The
same file layout as the Node server (``{"plugins": {id: {key: answer}}}``), so a data folder is portable."""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
from typing import Any, Optional

logger = logging.getLogger("qodalis_server.server_plugins.setup_answers")

#: The file of the kept answers, in the server plugins folder.
QD_SETUP_ANSWERS_FILE = "setup-answers.json"


def _is_answer(v: Any) -> bool:
    if not isinstance(v, dict):
        return False
    if "secret" in v:
        return isinstance(v["secret"], str) and v["secret"] != ""
    if "secretRef" in v:
        return isinstance(v["secretRef"], str) and v["secretRef"] != ""
    return "value" in v


class QdSetupAnswers:
    """``IQdPluginSetupAnswers`` on the file: ``get`` / ``put`` / ``delete`` per plugin id."""

    def __init__(self, directory: str) -> None:
        self.dir = directory
        self._lock = threading.Lock()

    @property
    def file(self) -> str:
        return os.path.join(self.dir, QD_SETUP_ANSWERS_FILE)

    def _read(self) -> dict[str, dict[str, dict[str, Any]]]:
        if not os.path.isfile(self.file):
            return {}
        try:
            with open(self.file, encoding="utf-8") as f:
                plugins = json.load(f).get("plugins")
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s is not readable JSON: %s", self.file, exc)
            return {}
        out: dict[str, dict[str, dict[str, Any]]] = {}
        if not isinstance(plugins, dict):
            return out
        for plugin, answers in plugins.items():
            if not isinstance(answers, dict):
                continue
            kept = {key: answer for key, answer in answers.items() if _is_answer(answer)}
            if kept:
                out[plugin] = kept
        return out

    def _write(self, plugins: dict[str, dict[str, dict[str, Any]]]) -> None:
        if not plugins:
            try:
                os.remove(self.file)
            except FileNotFoundError:
                pass
            return
        os.makedirs(self.dir, exist_ok=True)
        temp = f"{self.file}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(json.dumps({"plugins": plugins}, indent=2, ensure_ascii=False) + "\n")
            os.replace(temp, self.file)
        except BaseException:
            try:
                os.remove(temp)
            except OSError:
                pass
            raise

    def get(self, plugin: str) -> dict[str, dict[str, Any]]:
        return dict(self._read().get(plugin, {}))

    def plugins(self) -> list[str]:
        """The plugins that have kept answers."""
        return list(self._read())

    async def put(self, plugin: str, answers: dict[str, Optional[dict[str, Any]]]) -> None:
        """Adds the answers; a ``None`` removes that key."""
        with self._lock:
            plugins = self._read()
            kept = dict(plugins.get(plugin, {}))
            for key, answer in answers.items():
                if answer is None:
                    kept.pop(key, None)
                else:
                    kept[key] = answer
            if kept:
                plugins[plugin] = kept
            else:
                plugins.pop(plugin, None)
            self._write(plugins)

    async def delete(self, plugin: str) -> None:
        """Removes the plugin's whole entry."""
        with self._lock:
            plugins = self._read()
            plugins.pop(plugin, None)
            self._write(plugins)

"""Applies the setup wizard's kept answers when an installed plugin loads (inside its ``context.settings(...)``), through
the config service so its validation, secret handling and audit hold."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from qodalis_server_abstractions.config import QdConfigCaller, QdConfigContext, QdConfigError

from .qd_setup_answers import QdSetupAnswers

#: The identity the kept answers are written as (the audit entry names it).
SETUP_CONTEXT = QdConfigContext(caller=QdConfigCaller(user_name="plugin setup"), via="api", permission_check=lambda _permission: True)


@dataclass
class SetupApplyHost:
    """What applying the kept answers needs of the server."""

    config: Any
    answers: QdSetupAnswers
    logger: logging.Logger
    #: The unscoped vault (typed answers of ``secret`` settings wait in it as ``setup:<id>:<key>``).
    secrets: Any = None


async def _forget(host: SetupApplyHost, answer: Optional[dict[str, Any]]) -> None:
    """Drops the vault secret of an answer (a typed secret that was not or no longer used)."""
    if answer and "secret" in answer and host.secrets is not None:
        try:
            await host.secrets.delete(answer["secret"])
        except Exception:  # noqa: BLE001
            pass


async def _value_of(host: SetupApplyHost, answer: dict[str, Any]) -> tuple[bool, Any]:
    """``(True, value)`` to write for an answer, or ``(False, reason)`` it cannot be."""
    if "value" in answer:
        return True, answer["value"]
    if "secretRef" in answer:
        return True, {"secretRef": answer["secretRef"]}
    if host.secrets is None:
        return False, "the secrets vault is not available"
    try:
        typed = await host.secrets.get(answer["secret"])
    except Exception:  # noqa: BLE001
        typed = None
    return (False, "the secret kept for it is gone") if typed is None else (True, typed)


async def apply_kept_answers(host: SetupApplyHost, plugin: str, provider_id: str, sections: Sequence[Any]) -> list[str]:
    """Applies the answers kept for a plugin to one ``context.settings(...)`` call: every kept answer whose key this call
    declares in exactly one section is written to that section through the config service, as the person who set it up.
    A key declared in two sections is ambiguous and dropped.  Applied and dropped answers leave the file.  Returns the
    keys the call claimed."""
    kept = host.answers.get(plugin)
    claimed: list[str] = []
    by_section: dict[str, list[str]] = {}
    for key in list(kept):
        declaring = [s for s in sections if any(x.key == key for x in s.settings)]
        if not declaring:
            continue
        claimed.append(key)
        if len(declaring) > 1:
            host.logger.warning(
                "%s: the setup answer for %s is dropped: %s declares it in %d sections (%s)",
                plugin, key, provider_id, len(declaring), ", ".join(s.id for s in declaring),
            )
            await _forget(host, kept[key])
            await host.answers.put(plugin, {key: None})
            continue
        by_section.setdefault(declaring[0].id, []).append(key)
    for section_id, keys in by_section.items():
        changes: dict[str, Any] = {}
        for key in keys:
            ok, resolved = await _value_of(host, kept[key])
            if not ok:
                host.logger.warning("%s: the setup answer for %s.%s.%s is dropped: %s", plugin, provider_id, section_id, key, resolved)
                await host.answers.put(plugin, {key: None})
            else:
                changes[key] = resolved
        # A rejected key is dropped and the rest written (the service rejects a section as a whole)
        for attempt in range(2):
            if not changes:
                break
            try:
                await host.config.update(provider_id, section_id, {"changes": changes}, SETUP_CONTEXT)
                for key in changes:
                    await _forget(host, kept[key])
                    await host.answers.put(plugin, {key: None})
                host.logger.info("%s: applied the setup answers for %s.%s: %s", plugin, provider_id, section_id, ", ".join(changes))
                break
            except Exception as exc:  # noqa: BLE001
                errors = exc.errors if isinstance(exc, QdConfigError) else None
                bad = [k for k in (errors or {}) if k in changes]
                if not bad or attempt == 1:
                    host.logger.warning("%s: the setup answers for %s.%s were not applied: %s", plugin, provider_id, section_id, exc)
                    for key in changes:
                        await _forget(host, kept[key])
                        await host.answers.put(plugin, {key: None})
                    break
                for key in bad:
                    host.logger.warning("%s: the setup answer for %s.%s.%s is dropped: %s", plugin, provider_id, section_id, key, errors[key])
                    await _forget(host, kept[key])
                    await host.answers.put(plugin, {key: None})
                    del changes[key]
    return claimed


async def finish_kept_answers(host: SetupApplyHost, plugin: str, reason: Optional[str] = None) -> None:
    """At the end of a plugin's load: whatever no call claimed is dropped (logged), the vault secrets of the dropped ones
    deleted, the entry removed."""
    rest = host.answers.get(plugin)
    for key, answer in rest.items():
        host.logger.warning("%s: the setup answer for %s is dropped: %s", plugin, key, reason or "the plugin declares no such setting")
        await _forget(host, answer)
    await host.answers.delete(plugin)

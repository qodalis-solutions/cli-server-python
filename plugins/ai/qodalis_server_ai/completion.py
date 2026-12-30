"""One model call without tools (spec 4.4 and 4.7): what other plugins get from ``AiService.complete``, and what the turn uses for the title of a
conversation and the summary of a long history.  It counts against the budget of the person, writes a usage row with the purpose of the caller, and
answers in a JSON schema when asked (with one repair call for a model that cannot do it by itself).

A request is a dict: ``purpose``, ``system?``, ``prompt`` (text or a list of messages), ``schema?``, ``model?`` (``assistant`` or ``small``, default
``small``), ``maxOutputTokens?``.  The result is ``{ text, structured?, usage }``."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .budget import budget_problem, iso, used_today_by
from .errors import AiError
from .json_schema import schema_problem
from .model import AiCapabilityError, AiProviderError
from .providers import AiProviders
from .sentences import SENTENCES
from .store import AiStore

#: What is assumed of a model the provider does not list and the settings do not describe.
UNKNOWN_CAPABILITIES: dict[str, Any] = {
    "tools": True, "parallelTools": False, "streaming": True, "images": False, "files": False, "reasoning": False, "structuredOutput": False, "promptCaching": False,
    "contextWindow": 128_000, "maxOutput": 4096,
}

TRIES = 3
RETRYABLE = {"rate_limited", "overloaded", "unavailable"}
DEFAULT_MAX_OUTPUT = 2048


def user_id_of(caller: Any) -> str:
    """The id of a caller given as a dict (``userId``) or as the server's ``QdCaller`` (``user_id``)."""
    if isinstance(caller, dict):
        return str(caller["userId"])
    return str(caller.user_id)


class AiCompletion:
    def __init__(self, *, store: AiStore, providers: AiProviders, settings: Callable[[], dict[str, Any]], connection: Callable[[], Any], now: Optional[Callable[[], datetime]] = None,
                 retry_delay_ms: Optional[Callable[[int, AiProviderError], float]] = None, logger: Any = None) -> None:
        self.store = store
        self.providers = providers
        self.settings = settings
        self.connection = connection
        self.now: Callable[[], datetime] = now or (lambda: datetime.now(timezone.utc))
        self.retry_delay_ms = retry_delay_ms
        self.logger = logger

    def _debug(self, message: str) -> None:
        if self.logger is not None:
            self.logger.debug(message)

    def model_id(self, which: str) -> str:
        s = self.settings()
        small = str(s.get("smallModel") or "").strip()
        return small if which == "small" and small else str(s["model"]).strip()

    async def refresh(self) -> None:
        """Asks the provider for its models (kept 10 minutes), so that ``capabilities`` can answer; a provider that cannot be asked leaves the manual models."""
        connection = self.connection()
        if connection and self.providers.for_connection(connection):
            try:
                await self.providers.models(connection, self.settings()["models"])
            except Exception:  # noqa: BLE001
                pass

    def capabilities(self, which: str = "assistant") -> Optional[dict[str, Any]]:
        """The capabilities of a configured model as far as they are known without asking; ``None``: the assistant is not configured."""
        connection = self.connection()
        id_ = self.model_id(which)
        if not connection or not id_ or not self.providers.for_connection(connection):
            return None
        manual = next((m for m in self.settings()["models"] if m["id"] == id_), None)
        if manual and manual.get("capabilities"):
            return manual["capabilities"]
        cached = next((m for m in (self.providers.cached_models(connection.name) or []) if m["id"] == id_), None)
        return (cached or {}).get("capabilities") or UNKNOWN_CAPABILITIES

    async def target(self, which: str) -> dict[str, Any]:
        """The provider, the connection and the model of a choice; not configured: 503 ``not_configured``."""
        connection = self.connection()
        provider = self.providers.for_connection(connection) if connection else None
        id_ = self.model_id(which)
        if not connection or provider is None or not id_:
            raise AiError("not_configured", SENTENCES["notConfigured"], 503)
        try:
            models = await self.providers.models(connection, self.settings()["models"])
        except Exception as error:  # noqa: BLE001
            self._debug(f"ai: the models of the connection could not be listed: {error}")
            models = self.settings()["models"]
        return {"provider": provider, "connection": connection, "id": id_, "capabilities": next((m.get("capabilities") for m in models if m["id"] == id_), None)}

    async def generate(self, *, purpose: str, user_id: str, which: str, messages: list[dict[str, Any]], conversation_id: Optional[str] = None, system: Optional[str] = None,
                       max_output_tokens: Optional[int] = None, response_schema: Optional[dict[str, Any]] = None, signal: Optional[asyncio.Event] = None) -> dict[str, Any]:
        """One call: the text and the usage; the usage row is written (also for a call that fails after it used tokens)."""
        target = await self.target(which)
        capabilities = target["capabilities"] or {}
        wanted = max_output_tokens or DEFAULT_MAX_OUTPUT
        request: dict[str, Any] = {"model": target["id"], "system": system or "", "messages": messages, "tools": [], "maxOutputTokens": min(wanted, capabilities.get("maxOutput") or wanted)}
        if response_schema:
            request["responseSchema"] = response_schema
        usage = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
        text = ""
        stop = signal or asyncio.Event()
        try:
            attempt = 1
            while True:
                text = ""
                before = dict(usage)
                try:
                    async for event in target["provider"].chat(request, target["connection"], stop):
                        if event["type"] == "text":
                            text += event["delta"]
                        elif event["type"] == "usage":
                            usage["input"] += event.get("input") or 0
                            usage["output"] += event.get("output") or 0
                            usage["cacheRead"] += event.get("cacheRead") or 0
                            usage["cacheWrite"] += event.get("cacheWrite") or 0
                        elif event["type"] == "end" and event.get("reason") == "error":
                            raise AiProviderError("unavailable", event.get("message") or SENTENCES["providerError"])
                    break
                except Exception as error:  # noqa: BLE001
                    usage = before
                    retry = isinstance(error, AiProviderError) and error.code in RETRYABLE and attempt < TRIES and not stop.is_set()
                    if not retry:
                        raise
                    delay = self.retry_delay_ms(attempt, error) if self.retry_delay_ms else (error.retry_after_ms if error.retry_after_ms is not None else 1000 * 2 ** (attempt - 1))
                    await asyncio.sleep(delay / 1000)
                    attempt += 1
        except Exception as error:  # noqa: BLE001
            raise self._failure(error) from error
        finally:
            await self._record(purpose, user_id, conversation_id, target, usage)
        return {"text": text, "usage": usage}

    def _failure(self, error: BaseException) -> BaseException:
        if isinstance(error, AiError):
            return error
        if isinstance(error, AiProviderError):
            if error.code == "auth":
                return AiError("provider_auth", SENTENCES["auth"], 502)
            if error.code == "context_too_long":
                return AiError("context_too_long", SENTENCES["contextTooLong"], 400)
        self._debug(f"ai: a model call failed: {error}")
        return AiError("provider_unavailable", SENTENCES["unavailable"], 503)

    async def _record(self, purpose: str, user_id: str, conversation_id: Optional[str], target: dict[str, Any], usage: dict[str, int]) -> None:
        if usage["input"] + usage["output"] + usage["cacheRead"] + usage["cacheWrite"] == 0:
            return
        prices = (target["capabilities"] or {}).get("prices")
        row: dict[str, Any] = {"userId": user_id, "purpose": purpose, "providerType": target["provider"].type, "model": target["id"], **usage, "at": iso(self.now())}
        if conversation_id:
            row["conversationId"] = conversation_id
        if prices:
            def price(key: str) -> Any:
                value = prices.get(key)
                return prices["input"] if value is None else value

            row["cost"] = (usage["input"] * prices["input"] + usage["output"] * prices["output"] + usage["cacheRead"] * price("cacheRead") + usage["cacheWrite"] * price("cacheWrite")) / 1_000_000
        await self.store.usage.add(row)

    async def complete(self, request: dict[str, Any], caller: Any, signal: Optional[asyncio.Event] = None) -> dict[str, Any]:
        """The call of another plugin: one model call, checked against what the model can do and the budget of the caller, with the repair of a schema answer."""
        which = request.get("model") or "small"
        target = await self.target(which)
        prompt = request["prompt"]
        messages = [{"role": "user", "parts": [{"kind": "text", "text": prompt}]}] if isinstance(prompt, str) else prompt
        parts = [p for m in messages if m["role"] != "tool" for p in m["parts"]]
        caps = target["capabilities"]
        if caps and any(p["kind"] == "image" for p in parts) and not caps.get("images"):
            raise AiCapabilityError("images", f"the model {target['id']} has no images capability: the request carries an image")
        if caps and any(p["kind"] == "file" for p in parts) and not caps.get("files"):
            raise AiCapabilityError("files", f"the model {target['id']} has no files capability: the request carries a file")
        user_id = user_id_of(caller)
        blocked = await budget_problem(self.store, self.settings, self.now, user_id)
        if blocked:
            raise AiError(blocked["code"], blocked["message"], 429)
        base = {"purpose": request["purpose"], "user_id": user_id, "which": which, "max_output_tokens": request.get("maxOutputTokens"), "signal": signal}
        system = request.get("system") or ""
        schema = request.get("schema")
        if not schema:
            return await self.generate(**base, system=system or None, messages=messages)
        native = bool(caps and caps.get("structuredOutput") is True)
        asked = system if native else (f"{system}\n\n" if system else "") + f"Answer only with one JSON value that fits this JSON Schema, with no other text:\n{json.dumps(schema, separators=(',', ':'), ensure_ascii=False)}"
        first = await self.generate(**base, system=asked or None, messages=messages, response_schema=schema if native else None)
        ok, value, reason = self._parse(first["text"], schema)
        if ok:
            return {**first, "structured": value}
        if native:
            raise AiError("invalid_output", f"The model's answer does not fit the schema: {reason}", 502)
        # One repair call: the model sees its answer and what is wrong with it
        repair = [*messages, {"role": "assistant", "parts": [{"kind": "text", "text": first["text"]}]},
                  {"role": "user", "parts": [{"kind": "text", "text": f"That answer is not valid ({reason}). Answer again with only the JSON value that fits the schema."}]}]
        second = await self.generate(**base, system=asked or None, messages=repair)
        usage = {k: first["usage"][k] + second["usage"][k] for k in ("input", "output", "cacheRead", "cacheWrite")}
        ok, value, reason = self._parse(second["text"], schema)
        if not ok:
            raise AiError("invalid_output", f"The model's answer does not fit the schema: {reason}", 502)
        return {"text": second["text"], "structured": value, "usage": usage}

    @staticmethod
    def _parse(text: str, schema: Any) -> tuple[bool, Any, str]:
        body = re.sub(r"\s*```$", "", re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.IGNORECASE))
        try:
            value = json.loads(body)
        except ValueError:
            return False, None, "it is not JSON"
        problem = schema_problem(schema, value)
        return (False, None, problem) if problem else (True, value, "")

    async def used_today(self, user_id: str) -> int:
        """What the person used today: the budget line of the status."""
        return await used_today_by(self.store, self.now(), user_id)

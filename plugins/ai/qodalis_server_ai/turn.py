"""The conversation turn of the AI assistant (spec sections 4.3 and 5): calls the model provider, runs the server's tools in process through the tool
service, asks the person before a change, and writes one ordered event stream per conversation.

A turn runs as the identity the conversation stores (``identity.py``), asked again before every model call and tool call; it is owned by one copy of the
server through a lease (``lease.py``); a graceful shutdown leaves it ``restarting`` and a crash leaves it ``running`` with a dead lease, for another copy to
take over.

What is not here: the title, the summary of a long history and the HTTP API (later tasks).  A caller is the dict of ``identity.py``; a tool is the dict of
``tool_list.py``; the tool service takes both (see ``tools_adapter.py``)."""

from __future__ import annotations

import asyncio
import json
import math
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from .safe_json import json_safe  # noqa: F401
from qodalis_server_abstractions.secrets import redact_secret_values  # noqa: F401  (re-exported for the tests)

from .approvals import approval_view, args_hash, canonical_json, decide_approval
from .budget import budget_problem, iso, used_today_by
from .builtin_tools import BUILTIN_NAMES, BUILTIN_TOOLS, BUNDLED_GUIDE, merge_loaded, merge_preloaded, pick_guide_topic, preload_names, run_builtin
from .errors import AiError
from .completion import UNKNOWN_CAPABILITIES
from .guard import OWN_SETTINGS_MESSAGE, targets_own_settings
from .history import estimate_tokens, fit_history, to_model_messages
from .identity import AiIdentity
from .instructions import build_instructions
from .lease import AI_DECIDED_EVENT, AI_STOP_EVENT, AiLease
from .model import AiProviderError, billable_tokens
from .providers import AiProviders
from .results import EVENT_RESULT_LIMIT, MODEL_RESULT_LIMIT, STORED_RESULT_LIMIT, close_open_calls, is_plain_object, redact_deep, restore_masked, store_result
from .sentences import SENTENCES
from .store import AiStore
from .title import make_title
from .tool_list import MAX_LISTED_TOOLS, AiToolInfo, filter_visible, select_tools, tool_areas

__all__ = ["AiError", "AiTurnRunner", "EVENT_RESULT_LIMIT", "MAX_TURNS_PER_USER", "MODEL_RESULT_LIMIT", "STORED_RESULT_LIMIT"]

#: The most turns one person may have running at once.
MAX_TURNS_PER_USER = 2
MAX_CONTEXT_BYTES = 2048
DEFAULT_IDLE_TIMEOUT_MS = 120_000
MODEL_TRIES = 3
MAX_OUTPUT_TOKENS = 16_384
#: The longest a shutdown waits for the turns it told to stop (they stop at once; this is for a tool that ignores its signal).
HALT_FORCE_S = 10.0
RETRYABLE = {"rate_limited", "overloaded", "unavailable"}
NO_SERVER = {"name": "Qodalis server", "version": "", "plugins": []}
SUMMARY_SYSTEM = ("Summarise the conversation so far for the assistant that will continue it: what the person wants, what was decided, what was done (with the names and ids of "
                  "things), and what is still open. Be complete and brief. Answer with the summary only.")


class IdentityEnded(Exception):
    """The identity of the turn ended (the session, the token or the access): the turn stops with ``identity_ended``."""


class ProviderTimeout(Exception):
    """The provider said nothing for ``idleTimeoutMs``."""


def _price(prices: dict[str, Any], key: str) -> Any:
    """A price, or the input price when it is missing or null (``??`` in Node)."""
    return prices[key] if prices.get(key) is not None else prices["input"]


def title_of(description: str) -> str:
    """The description of a tool as one short line."""
    line = next((l.strip() for l in description.split("\n") if l.strip()), "")
    return f"{line[:119]}…" if len(line) > 120 else line


def provider_failure(error: Any) -> dict[str, str]:
    """What the person is told when a model call fails for good: a fixed sentence per code, never the provider's own message (it may name a URL)."""
    if isinstance(error, AiProviderError):
        if error.code == "auth":
            return {"code": "provider_auth", "message": SENTENCES["auth"]}
        if error.code == "context_too_long":
            return {"code": "context_too_long", "message": SENTENCES["contextTooLong"]}
    return {"code": "provider_unavailable", "message": SENTENCES["unavailable"]}


def _call_key(name: str, args: Any) -> str:
    """The key of a call in the failures of a turn: the tool name and the canonical JSON of its arguments."""
    return f"{name} {canonical_json(args)}"


class Run:
    def __init__(self, conversation_id: str, caller: dict[str, Any]) -> None:
        self.conversation_id = conversation_id
        self.user_id: str = caller["userId"]
        self.turn_id = str(uuid.uuid4())
        #: The person's identity for this turn: the stored one, read again before every call (``refresh``).
        self.caller = caller
        #: Set to stop the turn.
        self.controller = asyncio.Event()
        self.task: Optional[asyncio.Task[None]] = None
        #: Model calls made by this run.
        self.steps = 0
        #: An empty answer was met once in this turn: the next one is not asked again.
        self.nudged = False
        #: The next model call is the one after an empty answer: its request ends with the note that asks for the answer.
        self.nudging = False
        #: The names of the tools the last model call was given (built-ins included): a call of any other tool is answered with ``toolLoaded``.
        self.listed: Optional[set[str]] = None
        #: The calls of this turn that returned an error (tool name and canonical JSON of the arguments) with the first 500 characters of the error.
        self.failed: dict[str, str] = {}
        #: A graceful shutdown began: no new provider call or tool call starts, the turn is left ``restarting``.
        self.halt = asyncio.Event()
        #: The shutdown grace ran out on a tool call: its outcome is not stored (the next copy says it is unknown).
        self.abandoned = False
        #: Another copy owns the conversation now: nothing is written.
        self.lost = False
        self.release_lease: Optional[Callable[[], None]] = None


class StreamState:
    def __init__(self) -> None:
        self.message_id = str(uuid.uuid4())
        self.parts: list[dict[str, Any]] = []
        self.usage: Optional[dict[str, int]] = None
        self.ended: Optional[dict[str, Any]] = None
        #: Something of this try reached the person or the history: the call is no longer retried.
        self.forwarded = False


def _options(title: str) -> Any:
    """The subscription options of the real event bus (``None`` for a bus that takes none, as the test bus)."""
    try:
        from qodalis_server_abstractions.events import QdEventSubscribeOptions

        return QdEventSubscribeOptions(title=title, system=True)
    except Exception:  # noqa: BLE001
        return None


class AiTurnDeps:
    """What the runner needs: ``store``, ``tools`` (the tool service), ``providers``, ``settings()``, ``connection()``; and optionally ``now``,
    ``idle_timeout_ms``, ``retry_delay_ms(attempt, error)``, ``guide``, ``instructions(input)``, ``server_info(caller)``, ``on_event(id, type)``,
    ``audit(entry)``, ``logger``, ``identity``, ``lease``, ``bus``, ``shell``, ``shutdown_grace_ms`` and ``completion`` (the model calls
    without tools: with it a long history is summarised and a conversation gets its title)."""

    def __init__(self, *, store: AiStore, tools: Any, providers: AiProviders, settings: Callable[[], dict[str, Any]], connection: Callable[[], Any],
                 now: Optional[Callable[[], datetime]] = None, idle_timeout_ms: Optional[int] = None, retry_delay_ms: Optional[Callable[[int, AiProviderError], float]] = None,
                 guide: Optional[list[dict[str, str]]] = None, instructions: Optional[Callable[[dict[str, Any]], str]] = None, server_info: Optional[Callable[[Any], Any]] = None,
                 on_event: Optional[Callable[[str, str], None]] = None, audit: Optional[Callable[[dict[str, Any]], None]] = None, logger: Any = None,
                 identity: Optional[AiIdentity] = None, lease: Optional[AiLease] = None, bus: Any = None, shell: Any = None, shutdown_grace_ms: Optional[int] = None, completion: Any = None) -> None:
        self.store = store
        self.completion = completion
        self.tools = tools
        self.providers = providers
        self.settings = settings
        self.connection = connection
        self.now = now
        self.idle_timeout_ms = idle_timeout_ms
        self.retry_delay_ms = retry_delay_ms
        self.guide = guide
        self.instructions = instructions
        self.server_info = server_info
        self.on_event = on_event
        self.audit = audit
        self.logger = logger
        self.identity = identity
        self.lease = lease
        self.bus = bus
        self.shell = shell
        self.shutdown_grace_ms = shutdown_grace_ms


async def _when_set(event: asyncio.Event, then: asyncio.Event) -> None:
    await event.wait()
    then.set()


class AiTurnRunner:
    """The turn runner: one per plugin; every method works on the conversations of the store."""

    def __init__(self, deps: AiTurnDeps) -> None:
        self.deps = deps
        self.now: Callable[[], datetime] = deps.now or (lambda: datetime.now(timezone.utc))
        self.idle_timeout_ms = deps.idle_timeout_ms if deps.idle_timeout_ms is not None else DEFAULT_IDLE_TIMEOUT_MS
        self.guide = deps.guide if deps.guide is not None else BUNDLED_GUIDE
        self.identity = deps.identity or AiIdentity(anonymous=lambda: {"userId": "anonymous", "userName": "Anonymous", "permissions": ["*"]}, now=self.now)
        self.runs: dict[str, Run] = {}
        self._locks: dict[str, list[Any]] = {}
        #: A graceful shutdown began on this runner: no run starts.
        self.halting = False
        #: The work after a turn that nobody waits for: ``idle`` and ``dispose`` wait for it.
        self._background: set[asyncio.Task[Any]] = set()
        #: Set by ``dispose``: the calls of the work in the background (titles) stop.
        self.background_signal = asyncio.Event()
        self._unsubscribe: list[Callable[[], None]] = []
        if deps.lease is not None:
            deps.lease.bind(self)
        if deps.bus is not None:
            self._unsubscribe.append(deps.bus.subscribe(AI_STOP_EVENT, self._on_stop_event, _options("Stops the turn of a conversation this copy runs")))
            self._unsubscribe.append(deps.bus.subscribe(AI_DECIDED_EVENT, self._on_decided_event, _options("Goes on with the turn of a conversation this copy runs after an approval was decided")))

    # ---- what the lease asks of the runner (AiLeaseHandlers) ----------------------------------------------------------------------------------------

    def running(self) -> list[str]:
        return list(self.runs)

    def lost(self, conversation_id: str) -> None:
        self.lose(conversation_id)

    async def interrupted(self, conversation: dict[str, Any]) -> None:
        await self.taken_interrupted(conversation)

    async def restarted(self, conversation: dict[str, Any]) -> None:
        await self.taken_restarted(conversation)

    async def halt(self) -> None:
        """Graceful shutdown: provider calls stop at once, tool calls get the grace, then every turn this copy owns is ``restarting``."""
        self.halting = True
        runs = list(self.runs.values())
        for run in runs:
            run.halt.set()
        grace = (self.deps.shutdown_grace_ms if self.deps.shutdown_grace_ms is not None else 10_000) / 1000
        tasks = [r.task for r in runs if r.task is not None]
        if tasks:
            await asyncio.wait(tasks, timeout=grace)
        rest = [r for r in runs if self.runs.get(r.conversation_id) is r]
        for run in rest:
            run.abandoned = True
            run.controller.set()
        rest_tasks = [r.task for r in rest if r.task is not None]
        if rest_tasks:
            # A tool that ignores its signal cannot hold the shutdown for ever
            await asyncio.wait(rest_tasks, timeout=HALT_FORCE_S)

    def _on_stop_event(self, event: Any) -> Any:
        cid = (getattr(event, "data", None) or {}).get("conversationId")
        # Only the copy that runs the turn answers
        if isinstance(cid, str) and cid in self.runs:
            self._track(self.stop(cid))

    def _on_decided_event(self, event: Any) -> Any:
        data = getattr(event, "data", None) or {}
        cid, user_id = data.get("conversationId"), data.get("userId")
        if not isinstance(cid, str) or not isinstance(user_id, str) or cid in self.runs:
            return
        # A decision made anywhere: if the conversation waited for it alone and nobody runs it, one copy (the first to write) resumes it
        self._track(self.resume_if_settled(cid, {"userId": user_id, "userName": "", "permissions": []}))

    def _track(self, coro: Awaitable[Any]) -> None:
        async def quiet() -> None:
            try:
                await coro
            except Exception:  # noqa: BLE001
                pass

        task = asyncio.ensure_future(quiet())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def track(self, coro: Awaitable[Any], what: str) -> None:
        """Runs work nobody waits for, that ``idle`` and ``dispose`` do wait for; a failure is logged."""
        async def logged() -> None:
            try:
                await coro
            except Exception as error:  # noqa: BLE001
                self._error(f"ai: {what} failed: {error}")

        self._track(logged())

    def _shutting_down(self) -> bool:
        return self.halting or (self.deps.lease is not None and self.deps.lease.closing)

    # ---- small helpers ------------------------------------------------------------------------------------------------------------------------------

    def stamp(self) -> str:
        return iso(self.now())

    def owner(self) -> Optional[dict[str, Any]]:
        return self.deps.lease.expect() if self.deps.lease else None

    def let_go(self) -> dict[str, Any]:
        return {"ownerId": None, "leaseUntil": None} if self.deps.lease else {}

    def lease_fields(self) -> dict[str, Any]:
        return self.deps.lease.fields() if self.deps.lease else {}

    def halted(self, run: Run) -> bool:
        """The turn is not stopped or halted by anything else than itself: no new provider call or tool call may start."""
        return run.halt.is_set()

    def caller_of(self, run: Run) -> dict[str, Any]:
        return run.caller

    async def emit(self, conversation_id: str, type_: str, data: Any) -> int:
        seq = await self.deps.store.events.append(conversation_id, type_, json_safe(data))
        try:
            if self.deps.on_event:
                self.deps.on_event(conversation_id, type_)
        except Exception as error:  # noqa: BLE001
            self._debug(f"ai: an event listener failed: {error}")
        return seq

    def _debug(self, message: str) -> None:
        if self.deps.logger is not None:
            self.deps.logger.debug(message)

    def _error(self, message: str) -> None:
        if self.deps.logger is not None:
            self.deps.logger.error(message)

    async def locked(self, conversation_id: str, fn: Callable[[], Awaitable[Any]]) -> Any:
        """Runs ``fn`` after the earlier work on the conversation: the end of a batch and a decision on its approvals never interleave."""
        entry = self._locks.setdefault(conversation_id, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                return await fn()
        finally:
            entry[1] -= 1
            if entry[1] == 0 and self._locks.get(conversation_id) is entry:
                del self._locks[conversation_id]

    async def _wait_lock(self, conversation_id: str) -> None:
        if conversation_id in self._locks:
            await self.locked(conversation_id, _nothing)

    @staticmethod
    async def _finished(run: Run) -> None:
        if run.task is not None:
            await asyncio.wait({run.task})

    # ---- the entry points ---------------------------------------------------------------------------------------------------------------------------

    async def send(self, conversation_id: str, caller: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
        """Step 1: checks, stores the person's message and starts the turn, which goes on without the request.  ``seq`` is the number of the ``turn`` event."""
        conversation = await self._owned_conversation(conversation_id, caller)
        settings = self.deps.settings()
        model = await self.resolve_model(settings)
        attachments = message.get("attachments") or []
        text = message.get("text") or ""
        context = message.get("context")
        if not text.strip() and not attachments:
            raise AiError("bad_request", "The message is empty.", 400)
        if context is not None and len(json.dumps(context, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > MAX_CONTEXT_BYTES:
            raise AiError("bad_request", "The page context is over 2 KiB.", 400)
        # From here to the registration nothing awaits, so two sends cannot both pass the checks
        # A restarting turn belongs to the copy that takes it over: a message now would leave its call without a result
        if conversation["status"] in ("running", "restarting"):
            raise AiError("turn_running", "The conversation is already running a turn.", 409)
        run = self.claim(conversation_id, caller)
        try:
            blocked = await self._budget_problem(caller["userId"])
            if blocked:
                raise AiError(blocked["code"], blocked["message"], 429)

            async def start() -> None:
                current = await self.deps.store.conversations.get(conversation_id)
                if current["status"] == "restarting":
                    raise AiError("turn_running", "The conversation is already running a turn.", 409)
                started = await self.deps.store.conversations.update(
                    conversation_id, {"status": "running", "providerType": model["provider"].type, "model": settings["model"], "auth": self._stored_auth(caller),
                                      **self.lease_fields(), "updatedAt": self.stamp()}, {"status": current["status"]})
                if not started:
                    raise AiError("turn_running", "The conversation is already running a turn.", 409)
                if current["status"] in ("waiting_approval", "interrupted"):
                    # A call decided but not run yet gets its own sentence and its approval a truthful end: it never ran
                    await close_open_calls(self, conversation_id, self._superseded_text, expire_approved=True)
                    await self.deps.store.approvals.expire(conversation_id)
                language = message.get("language")
                await self.deps.store.messages.append({
                    "id": str(uuid.uuid4()), "conversationId": conversation_id, "role": "user", "parts": [{"kind": "text", "text": text}, *attachments],
                    **({"context": {**(context or {}), **({"language": language} if language else {})}} if context is not None or language else {}),
                    "createdAt": self.stamp(),
                })

            await self.locked(conversation_id, start)
        except BaseException:
            self.release(run)
            # A decision that arrived while this send held the run slot could not resume the turn: a conversation never stays waiting with nothing pending
            try:
                await self.resume_if_settled(conversation_id, caller)
            except Exception:  # noqa: BLE001
                pass
            raise
        seq = await self.emit(conversation_id, "turn", {"turnId": run.turn_id})
        self.launch(run, False)
        return {"turnId": run.turn_id, "seq": seq}

    async def continue_(self, conversation_id: str, caller: dict[str, Any]) -> dict[str, Any]:
        """Goes on with an interrupted conversation (the person's next request brings a fresh identity): decided approvals run, approvals still pending
        make it wait again, and the model is called again.  The conversation is then ``running`` and owned by this copy."""
        conversation = await self._owned_conversation(conversation_id, caller)
        if conversation["status"] in ("running", "restarting"):
            raise AiError("turn_running", "The conversation is already running a turn.", 409)
        if conversation["status"] != "interrupted":
            raise AiError("bad_request", "The conversation has nothing to continue.", 400)
        settings = self.deps.settings()
        model = await self.resolve_model(settings)
        run = self.claim(conversation_id, caller)
        try:
            blocked = await self._budget_problem(caller["userId"])
            if blocked:
                raise AiError(blocked["code"], blocked["message"], 429)
            started = await self.deps.store.conversations.update(
                conversation_id, {"status": "running", "providerType": model["provider"].type, "model": settings["model"], "auth": self._stored_auth(caller),
                                  **self.lease_fields(), "updatedAt": self.stamp()}, {"status": "interrupted"})
            if not started:
                raise AiError("turn_running", "The conversation is already running a turn.", 409)
        except BaseException:
            self.release(run)
            raise
        seq = await self.emit(conversation_id, "turn", {"turnId": run.turn_id})
        self.launch(run, True)
        return {"turnId": run.turn_id, "seq": seq}

    def _stored_auth(self, caller: dict[str, Any]) -> dict[str, Any]:
        """The auth context of a request as the conversation stores it."""
        return self.identity.capture(caller)

    @staticmethod
    def _superseded_text(approval: Optional[dict[str, Any]]) -> str:
        """What a call that was waiting for a decision when the person wrote again is told, by what became of its approval."""
        if approval and approval["status"] == "approved":
            return SENTENCES["supersededDecided"]
        if approval and approval["status"] == "denied":
            return f"{SENTENCES['declined']} Reason: {approval['reason']}" if approval.get("reason") else SENTENCES["declined"]
        return SENTENCES["superseded"]

    async def resume_if_settled(self, conversation_id: str, caller: dict[str, Any]) -> None:
        """A ``waiting_approval`` conversation whose approvals are all decided and that has no run (a send took the slot and failed): resumes it."""
        async def go() -> None:
            conversation = await self.deps.store.conversations.get(conversation_id)
            if not conversation or conversation["status"] != "waiting_approval" or await self.deps.store.approvals.pending(conversation_id):
                return
            try:
                run = self.claim(conversation_id, caller, False)
            except AiError:
                return
            resumed = await self.deps.store.conversations.update(conversation_id, {"status": "running", **self.lease_fields(), "updatedAt": self.stamp()}, {"status": "waiting_approval"})
            if not resumed:
                return self.release(run)
            self.launch(run, True)

        await self.locked(conversation_id, go)

    async def decide(self, conversation_id: str, approval_id: str, caller: dict[str, Any], d: dict[str, Any]) -> None:
        """Decides a pending approval.  When it was the last one of the batch the turn goes on (the work continues without the request).  ``d``:
        ``decision`` (``approve`` or ``deny``), ``scope?`` (``once`` or ``conversation``), ``args?`` (edited arguments) and ``reason?``."""
        await self._owned_conversation(conversation_id, caller)
        # Nothing is recorded that this copy could not go on with: the approval stays pending and the person decides again on the next copy
        if self._shutting_down():
            raise AiError("shutting_down", "The server is restarting. Try again in a moment.", 503)
        approval = await self.deps.store.approvals.get(approval_id)
        if not approval or approval["conversationId"] != conversation_id:
            raise AiError("not_found", "Approval not found.", 404)
        if approval["status"] != "pending":
            raise AiError("approval_stale", "The approval was already decided.", 409)
        settings = self.deps.settings()
        approving = d["decision"] == "approve"
        edited: Optional[dict[str, Any]] = None
        if approving and "args" in d:
            args = d["args"]
            if not is_plain_object(args):
                raise AiError("bad_request", SENTENCES["notAnObject"], 400)
            # The view showed the arguments redacted: a value sent back as it was shown is the original again
            args = restore_masked(args, approval["args"])
            if targets_own_settings(approval["tool"], args):
                raise AiError("bad_request", OWN_SETTINGS_MESSAGE, 400)
            builtin = approval["tool"] in BUILTIN_NAMES
            invalid = None if builtin else await self._attempt(self.deps.tools.validate(caller, approval["tool"], args), SENTENCES["unknownTool"])
            if invalid:
                raise AiError("bad_request", f"Invalid arguments for tool {approval['tool']}: {invalid}", 400)
            # The class of the arguments that will run, not of the ones the model sent
            cls = "read" if builtin else await self._attempt(self.deps.tools.classify(caller, approval["tool"], args), "destructive")
            edited = {"args": args, "argsHash": args_hash(args), "class": cls}
        approved_class = edited["class"] if edited else approval["class"]
        if approving and d.get("scope") == "conversation" and not decide_approval(tool=approval["tool"], cls=approved_class, always_ask=settings["alwaysAsk"], grants=[])["canGrant"]:
            raise AiError("bad_request", "This call cannot be approved for the whole conversation.", 400)

        async def go() -> None:
            # Take the conversation's run slot first (nothing awaits between the check and the claim), so a send cannot start a second run in the
            # gaps below; a run that is already there picks the decision up at the end of its batch
            try:
                reserved: Optional[Run] = self.claim(conversation_id, caller, False)
            except AiError:
                reserved = None
            resuming: Optional[Run] = None
            try:
                if reserved is not None:
                    pending = await self.deps.store.approvals.pending(conversation_id)
                    if all(a["id"] == approval_id for a in pending) and self._active_turns_of(caller["userId"]) - 1 >= MAX_TURNS_PER_USER:
                        raise AiError("too_many_turns", "You already have two turns running.", 429)
                resuming = await self._record(conversation_id, approval_id, approval, caller, d, edited, reserved)
            finally:
                if reserved is not None and reserved is not resuming:
                    self.release(reserved)
            if resuming is not None:
                self.launch(resuming, True)

        await self.locked(conversation_id, go)

    @staticmethod
    async def _attempt(coro: Awaitable[Any], fallback: Any) -> Any:
        """The result of ``coro``; ``fallback`` when it raises."""
        try:
            return await coro
        except Exception:  # noqa: BLE001
            return fallback

    async def _record(self, conversation_id: str, approval_id: str, approval: dict[str, Any], caller: dict[str, Any], d: dict[str, Any], edited: Optional[dict[str, Any]],
                      reserved: Optional[Run]) -> Optional[Run]:
        """Records the decision under the lock; the run to start when it was the last one of the batch (and a slot was reserved)."""
        approving = d["decision"] == "approve"
        decision = {"status": "approved" if approving else "denied", **({"scope": d.get("scope") or "once"} if approving else {}), **({"reason": d["reason"]} if d.get("reason") else {}),
                    "decidedBy": caller["userId"], "decidedAt": self.stamp(), **(edited or {})}
        if not await self.deps.store.approvals.decide(approval_id, decision):
            raise AiError("approval_stale", "The approval was already decided.", 409)
        if approving and d.get("scope") == "conversation":
            current = await self.deps.store.conversations.get(conversation_id)
            if approval["tool"] not in current["grants"]:
                await self.deps.store.conversations.update(conversation_id, {"grants": [*current["grants"], approval["tool"]]})
        if self.deps.audit:
            self.deps.audit({"action": "ai.approval.approved" if approving else "ai.approval.denied", "conversationId": conversation_id, "tool": approval["tool"],
                             "argsHash": (edited or approval)["argsHash"], "class": (edited or approval)["class"], "userId": caller["userId"], "userName": caller["userName"]})
        await self.emit(conversation_id, "approval-decided", {"approvalId": approval_id, "status": "approved" if approving else "denied"})
        # The identity of the turn is the one of the person's last request on it (the decision is one)
        await self.deps.store.conversations.update(conversation_id, {"auth": self._stored_auth(caller)})
        # Announced so that a copy that owns the turn, or one that can resume it, hears of it
        if self.deps.bus is not None:
            self._track(self.deps.bus.publish(AI_DECIDED_EVENT, {"conversationId": conversation_id, "userId": caller["userId"]}))
        # A run that is still busy with the batch picks the decision up when the batch ends; otherwise the last decision resumes the turn
        if reserved is None or await self.deps.store.approvals.pending(conversation_id):
            return None
        resumed = await self.deps.store.conversations.update(conversation_id, {"status": "running", **self.lease_fields(), "updatedAt": self.stamp()}, {"status": "waiting_approval"})
        return reserved if resumed else None

    async def stop(self, conversation_id: str) -> None:
        """Stops the running turn (the provider call and the tools see their signal set) and waits until it has ended; a conversation that waits for
        approvals is closed."""
        run = self.runs.get(conversation_id)
        if run is not None:
            run.controller.set()
            await self._finished(run)
            # A decision that holds the slot starts its run only now: that run sees the stop, and nothing approved runs
            await self._wait_lock(conversation_id)
            if self.runs.get(conversation_id) is run:
                await self._finished(run)
            return

        async def go() -> None:
            conversation = await self.deps.store.conversations.get(conversation_id)
            if conversation and conversation["status"] == "running" and self.deps.bus is not None:
                # The turn runs on another copy: it stops it
                try:
                    await self.deps.bus.publish(AI_STOP_EVENT, {"conversationId": conversation_id})
                except Exception:  # noqa: BLE001
                    pass
                return
            if not conversation or conversation["status"] != "waiting_approval":
                return
            await close_open_calls(self, conversation_id, SENTENCES["stopped"], expire_approved=True)
            await self.deps.store.approvals.expire(conversation_id)
            await self.deps.store.conversations.update(conversation_id, {"status": "idle", "updatedAt": self.stamp()})
            await self.emit(conversation_id, "done", {"status": "stopped"})

        await self.locked(conversation_id, go)

    async def idle(self, conversation_id: str) -> None:
        """Resolves when no turn of the conversation is running (the tests wait on it)."""
        run = self.runs.get(conversation_id)
        while run is not None:
            await self._finished(run)
            run = self.runs.get(conversation_id)
        await self._wait_lock(conversation_id)
        while self._background:
            await asyncio.wait(list(self._background))

    async def dispose(self) -> None:
        """Aborts every running turn and waits for them: nothing keeps running (timers, provider calls) after it."""
        for off in self._unsubscribe:
            off()
        self._unsubscribe.clear()
        runs = list(self.runs.values())
        for run in runs:
            run.controller.set()
        self.background_signal.set()
        tasks = [r.task for r in runs if r.task is not None] + list(self._background)
        if tasks:
            await asyncio.wait(tasks)
        for run in runs:
            if run.release_lease:
                run.release_lease()

    # ---- runs ---------------------------------------------------------------------------------------------------------------------------------------

    async def refresh(self, run: Run) -> None:
        """Asks the identity stored on the conversation who the person is now (permissions as they are, no request).  Nothing back: the identity ended and
        the turn stops with ``identity_ended``.  Called before every model call and every tool call."""
        conversation = await self.deps.store.conversations.get(run.conversation_id)
        stored = conversation.get("auth") if conversation else None
        # A conversation with no stored identity (made outside ``send``) keeps the identity the run started with
        if not AiIdentity.is_stored(stored):
            return
        caller = await self.identity.current(stored)
        if caller is None:
            raise IdentityEnded()
        run.caller = caller

    def _active_turns_of(self, user_id: str) -> int:
        return sum(1 for r in self.runs.values() if r.user_id == user_id)

    def claim(self, conversation_id: str, caller: dict[str, Any], limit: bool = True) -> Run:
        """The one place a run is registered: it refuses (nothing awaits between the check and the registration) when the conversation has a run or the
        person has two running turns.  ``limit=False`` skips the second check (decide checks it itself before it records a decision)."""
        if self._shutting_down():
            raise AiError("shutting_down", "The server is restarting. Try again in a moment.", 503)
        if conversation_id in self.runs:
            raise AiError("turn_running", "The conversation is already running a turn.", 409)
        if limit and self._active_turns_of(caller["userId"]) >= MAX_TURNS_PER_USER:
            raise AiError("too_many_turns", "You already have two turns running.", 429)
        run = Run(conversation_id, caller)
        self.runs[conversation_id] = run
        if self.deps.lease is not None:
            run.release_lease = self.deps.lease.hold(conversation_id)
        return run

    def release(self, run: Run) -> None:
        """The run leaves the map and its lease is no longer renewed."""
        if self.runs.get(run.conversation_id) is run:
            del self.runs[run.conversation_id]
        if run.release_lease:
            run.release_lease()

    def launch(self, run: Run, resume: bool) -> None:
        """Starts the work of a registered run in the background; the run leaves the map when it ends."""
        async def body() -> None:
            try:
                if resume:
                    await self.settle_decided(run)
                    # Approvals still pending make the conversation wait; a call nobody will answer is closed so that the next request is valid
                    if not self.halted(run) and not run.controller.is_set():
                        if await self.end_batch(run):
                            return
                        await close_open_calls(self, run.conversation_id, SENTENCES["interrupted"])
                await self.loop(run, not resume)
            except IdentityEnded:
                try:
                    await self.end_identity(run)
                except Exception as error:  # noqa: BLE001
                    await self.crash(run, error)
            except Exception as error:  # noqa: BLE001
                await self.crash(run, error)
            finally:
                self.release(run)

        run.task = asyncio.ensure_future(body())

    async def crash(self, run: Run, error: BaseException) -> None:
        """An unexpected failure (a store that fails): end the turn as an error if it can still be written."""
        self._error(f"ai: the turn of conversation {run.conversation_id} failed: {error}")
        try:
            await self.finish(run, "error", "internal_error", SENTENCES["internal"])
        except Exception:  # noqa: BLE001
            pass  # the store is gone: the conversation stays as it is for the takeover

    async def _owned_conversation(self, conversation_id: str, caller: dict[str, Any]) -> dict[str, Any]:
        conversation = await self.deps.store.conversations.get(conversation_id)
        if not conversation or conversation["userId"] != caller["userId"]:
            raise AiError("not_found", "Conversation not found.", 404)
        return conversation

    async def resolve_model(self, settings: dict[str, Any]) -> dict[str, Any]:
        """The provider, the connection and the capabilities of the model of the settings; a model without tools cannot be the assistant."""
        connection = self.deps.connection()
        provider = self.deps.providers.for_connection(connection) if connection else None
        if not connection or provider is None or not settings["model"].strip():
            raise AiError("not_configured", SENTENCES["notConfigured"], 503)
        try:
            models = await self.deps.providers.models(connection, settings["models"])
        except Exception as error:  # noqa: BLE001
            self._debug(f"ai: the models of the connection could not be listed: {error}")
            models = settings["models"]
        capabilities = next((m.get("capabilities") for m in models if m["id"] == settings["model"]), None)
        if capabilities and capabilities.get("tools") is False:
            raise AiError("capability_missing", "The model of the assistant has no tools capability.", 400, {"capability": "tools"})
        return {"provider": provider, "connection": connection, "capabilities": capabilities}

    # ---- the loop: steps 2 to 6 ---------------------------------------------------------------------------------------------------------------------

    async def loop(self, run: Run, preload: bool = True) -> None:
        """``preload``: a person's message started this turn (a turn that goes on after an approval, a ``continue`` or a takeover does not preload again)."""
        while True:
            if self.halted(run):
                return await self.suspend(run)
            if run.controller.is_set():
                return await self.finish(run, "stopped")
            if run.steps >= self.deps.settings()["maxSteps"]:
                return await self.finish(run, "limit")
            await self.refresh(run)
            used = await used_today_by(self.deps.store, self.now(), run.user_id)
            blocked = await self._budget_problem(run.user_id, used)
            if blocked:
                return await self.finish(run, "error", blocked["code"], blocked["message"])
            if preload and run.steps == 0:
                await self.preload_tools(run)
            run.steps += 1
            outcome = await self.model_call(run, used)
            run.nudging = False
            if outcome["kind"] == "halted" or self.halted(run):
                return await self.suspend(run)
            if outcome["kind"] == "stopped":
                return await self.finish(run, "stopped")
            if outcome["kind"] == "error":
                return await self.finish(run, "error", outcome["code"], outcome["message"])
            if outcome["kind"] == "answer":
                return await self.finish(run, "completed")
            if outcome["kind"] == "empty":
                run.nudged = True
                run.nudging = True
                continue
            await self.run_calls(run, outcome["calls"])
            if self.halted(run):
                return await self.suspend(run)
            if run.controller.is_set():
                return await self.finish(run, "stopped")
            if await self.end_batch(run):
                return
            await self.settle_decided(run)
            if self.halted(run):
                return await self.suspend(run)

    async def finish(self, run: Run, status: str, code: Optional[str] = None, message: Optional[str] = None) -> None:
        """Ends the turn: the conversation is ``idle`` (written before the ``done`` event, so a client that reads on ``done`` sees it), then the event."""
        async def go() -> None:
            if await self.not_ours(run):
                return
            if status in ("stopped", "error"):
                await close_open_calls(self, run.conversation_id, SENTENCES["stopped"], expire_approved=True)
                await self.deps.store.approvals.expire(run.conversation_id)
            if not await self.deps.store.conversations.update(run.conversation_id, {"status": "idle", **self.let_go(), "updatedAt": self.stamp()}, self.owner()):
                return self.lose(run.conversation_id)
            await self.emit(run.conversation_id, "done", {"status": status, **({"code": code} if code else {}), **({"message": message} if message else {})})
            self.release(run)

        await self.locked(run.conversation_id, go)
        # After the first completed turn the conversation gets its title (the turn is over for the person; this goes on in the background of the run)
        if status == "completed":
            self._track(make_title(self, run))

    async def end_batch(self, run: Run) -> bool:
        """Waits when an approval of the batch is pending.  A decision another copy made between the read of the pending approvals and the write of
        ``waiting_approval`` found the status ``running`` and could not resume: look again once the status is written, and go on when nothing is pending."""
        if not await self._end_batch_once(run):
            return False
        if not run.lost:
            try:
                await self.resume_if_settled(run.conversation_id, run.caller)
            except Exception:  # noqa: BLE001
                pass
        return True

    async def _end_batch_once(self, run: Run) -> bool:
        """True when the turn must wait: an approval of the batch is still pending (the run ends as ``waiting_approval``)."""
        async def go() -> bool:
            if await self.not_ours(run):
                return True
            if not await self.deps.store.approvals.pending(run.conversation_id):
                return False
            if not await self.deps.store.conversations.update(run.conversation_id, {"status": "waiting_approval", **self.let_go(), "updatedAt": self.stamp()}, self.owner()):
                self.lose(run.conversation_id)
                return True
            await self.emit(run.conversation_id, "done", {"status": "waiting_approval"})
            self.release(run)
            return True

        return await self.locked(run.conversation_id, go)

    # ---- ownership: what the lease asks of the turn -------------------------------------------------------------------------------------------------

    async def not_ours(self, run: Run) -> bool:
        """True when another copy owns the conversation now.  Asked through a conditional write (the lease renewal, ``expect.ownerId``), so the check and
        the proof of ownership are one atomic step of the store; a copy that finds it lost stops the run and logs once.  Called before each batch of
        writes a run makes."""
        if run.lost:
            return True
        lease = self.deps.lease
        if lease is None:
            return False
        if await self.deps.store.conversations.update(run.conversation_id, {"leaseUntil": lease.fields()["leaseUntil"]}, lease.expect()):
            return False
        self._error(f"ai: conversation {run.conversation_id} belongs to another copy of the server now; this copy stops its turn and writes nothing more")
        self.lose(run.conversation_id)
        return True

    def lose(self, conversation_id: str) -> None:
        """The lease of a conversation passed to another copy: the turn stops and writes nothing more."""
        run = self.runs.get(conversation_id)
        if run is None:
            return
        run.lost = True
        run.controller.set()
        run.halt.set()
        self.release(run)

    async def suspend(self, run: Run) -> None:
        """A graceful shutdown: the turn is left ``restarting`` with its lease over, for another copy to take it."""
        async def go() -> None:
            if await self.not_ours(run):
                return
            lease = self.deps.lease
            patch = lease.expired() if lease else {}
            if not await self.deps.store.conversations.update(run.conversation_id, {"status": "restarting", **patch, "updatedAt": self.stamp()}, self.owner()):
                return self.lose(run.conversation_id)
            await self.emit(run.conversation_id, "restarting", {})
            self.release(run)

        await self.locked(run.conversation_id, go)

    async def taken_interrupted(self, conversation: dict[str, Any]) -> None:
        """A turn a crash left ``running`` (this copy took it over): its open calls are answered and it ends as ``interrupted``."""
        async def go() -> None:
            await close_open_calls(self, conversation["id"], SENTENCES["interrupted"], keep=lambda a: bool(a) and a["status"] == "pending")
            if not await self.deps.store.conversations.update(conversation["id"], {"status": "interrupted", **self.let_go(), "updatedAt": self.stamp()}, self.owner()):
                return
            await self.emit(conversation["id"], "done", {"status": "error", "code": "interrupted", "message": SENTENCES["interruptedTurn"]})

        await self.locked(conversation["id"], go)

    async def taken_restarted(self, conversation: dict[str, Any]) -> None:
        """A turn a graceful shutdown left ``restarting``: its open calls are answered and it goes on by itself while the identity still revalidates."""
        async def go() -> Optional[Run]:
            await close_open_calls(self, conversation["id"], SENTENCES["restarted"], keep=lambda a: bool(a) and a["status"] == "pending")
            stored = conversation.get("auth")
            caller = None
            if AiIdentity.is_stored(stored):
                try:
                    caller = await self.identity.current(stored)
                except Exception:  # noqa: BLE001
                    caller = None
            if caller is None:
                await self.deps.store.conversations.update(conversation["id"], {"status": "interrupted", **self.let_go(), "updatedAt": self.stamp()}, self.owner())
                await self.emit(conversation["id"], "done", {"status": "error", "code": "identity_ended", "message": SENTENCES["identityEnded"]})
                return None
            try:
                taken = self.claim(conversation["id"], caller, False)
            except AiError:
                return None
            if not await self.deps.store.conversations.update(conversation["id"], {"status": "running", "updatedAt": self.stamp()}, {**self.owner(), "status": "restarting"}):
                self.release(taken)
                return None
            return taken

        run = await self.locked(conversation["id"], go)
        if run is None:
            return
        await self.emit(conversation["id"], "turn", {"turnId": run.turn_id})
        self.launch(run, True)

    async def end_identity(self, run: Run) -> None:
        """The identity ended: calls that nobody decided are closed, the decided and the pending ones wait for **Continue**; the commands the conversation
        started stop."""
        async def go() -> None:
            if await self.not_ours(run):
                return
            await close_open_calls(self, run.conversation_id, SENTENCES["identityEndedCall"], keep=lambda a: a is not None)
            if not await self.deps.store.conversations.update(run.conversation_id, {"status": "interrupted", **self.let_go(), "updatedAt": self.stamp()}, self.owner()):
                return self.lose(run.conversation_id)
            await self.emit(run.conversation_id, "done", {"status": "error", "code": "identity_ended", "message": SENTENCES["identityEnded"]})
            self.release(run)

        await self.locked(run.conversation_id, go)
        if self.deps.shell is not None:
            try:
                await self.deps.shell.stop_started_by({"kind": "ai", "id": run.conversation_id})
            except Exception:  # noqa: BLE001
                pass

    # ---- budgets ------------------------------------------------------------------------------------------------------------------------------------

    def _budget_problem(self, user_id: str, used_today: Optional[int] = None) -> Awaitable[Optional[dict[str, str]]]:
        """The budget that is used up: the person's day first, then the server's month."""
        return budget_problem(self.deps.store, self.deps.settings, self.now, user_id, used_today)

    # ---- steps 2 and 3: the request and the model call ----------------------------------------------------------------------------------------------

    async def visible_tools(self, run: Run) -> list[AiToolInfo]:
        return filter_visible(await self.deps.tools.list(self.caller_of(run)), self.deps.settings())

    async def model_call(self, run: Run, used_before: int) -> dict[str, Any]:
        """One model call with its tries; stores the assistant message and tells what comes next."""
        try:
            model = await self.resolve_model(self.deps.settings())
        except Exception as error:  # noqa: BLE001
            self._error(f"ai: the model of conversation {run.conversation_id} cannot be used: {error}")
            return {"kind": "error", "code": "not_configured", "message": SENTENCES["notConfigured"]}
        conversation = await self.deps.store.conversations.get(run.conversation_id)
        stored = await self.deps.store.messages.all(run.conversation_id)
        request = await self.build_request(run, model, stored, conversation)
        squeezed = False
        state = StreamState()
        failure: Optional[BaseException] = None
        try:
            attempt = 1
            while True:
                try:
                    await self.stream(run, model, request, state, used_before)
                    break
                except Exception as error:  # noqa: BLE001
                    # The provider says the request is too long: summarise the oldest turns (once) and ask again
                    if (isinstance(error, AiProviderError) and error.code == "context_too_long" and not squeezed and self.deps.completion is not None and not state.forwarded
                            and not run.controller.is_set() and not self.halted(run)):
                        squeezed = True
                        squeeze = {"changed": False}
                        smaller = await self.build_request(run, model, stored, conversation, squeeze)
                        if squeeze["changed"]:
                            request = smaller
                            continue
                    retry = (isinstance(error, AiProviderError) and error.code in RETRYABLE and attempt < MODEL_TRIES and not state.forwarded
                             and not run.controller.is_set() and not self.halted(run))
                    if not retry:
                        raise
                    delay = self.deps.retry_delay_ms(attempt, error) if self.deps.retry_delay_ms else (error.retry_after_ms if error.retry_after_ms is not None else 1000 * 2 ** (attempt - 1))
                    await self.sleep(run, delay)
                    attempt += 1
        except Exception as error:  # noqa: BLE001
            failure = error
        finally:
            await self.record_usage(run, model, state)
        return await self.after_call(run, model, state, failure, stored)

    async def after_call(self, run: Run, model: dict[str, Any], state: StreamState, failure: Optional[BaseException], stored: list[dict[str, Any]]) -> dict[str, Any]:
        """Stores what the call produced and decides what comes next."""
        # A provider call cut off by a shutdown leaves nothing: the next copy makes the call again
        if self.halted(run) and (failure is not None or state.ended is None):
            return {"kind": "halted"}
        aborted = run.controller.is_set()
        calls = [p for p in state.parts if p["kind"] == "tool-call"]
        if failure is not None or aborted or state.ended is None:
            # Keep what was shown (never a half-made call), then say how it ended
            shown = [p for p in state.parts if p["kind"] != "tool-call"]
            if shown:
                await self.store_assistant(run, state.message_id, shown, None, model)
            if aborted:
                return {"kind": "stopped"}
            if failure is None:
                return {"kind": "error", "code": "provider_unavailable", "message": SENTENCES["noEnd"]}
            if isinstance(failure, ProviderTimeout):
                return {"kind": "error", "code": "provider_unavailable", "message": SENTENCES["timeout"]}
            return {"kind": "error", **provider_failure(failure)}
        end = state.ended
        if end["reason"] == "error":
            shown = [p for p in state.parts if p["kind"] != "tool-call"]
            if shown:
                await self.store_assistant(run, state.message_id, shown, None, model)
            return {"kind": "error", "code": "provider_unavailable", "message": SENTENCES["providerError"]}
        parts = state.parts
        if end["reason"] == "refused" and not calls and not any(p["kind"] == "text" and p["text"].strip() for p in parts):
            text = (end.get("message") or "").strip() or SENTENCES["refused"]
            parts = [*parts, {"kind": "text", "text": text}]
            await self.emit(run.conversation_id, "text", {"messageId": state.message_id, "delta": text})
        # The model stopped with nothing to say: once per turn it is asked again, then the person is told
        if end["reason"] == "stop" and not calls and not any(p["kind"] == "text" and p["text"].strip() for p in parts):
            if not run.nudged:
                if parts:
                    await self.store_assistant(run, state.message_id, parts, end.get("providerData"), model)
                return {"kind": "empty"}
            parts = [*parts, {"kind": "text", "text": SENTENCES["noAnswer"]}]
            await self.emit(run.conversation_id, "text", {"messageId": state.message_id, "delta": SENTENCES["noAnswer"]})
        # A second use of an id in one answer gets its own id: the history sent back to the provider must not repeat one
        # ... and so does an id an earlier step of the conversation used (providers that count calls from 0 repeat them)
        seen = {p["callId"] for m in stored for p in m["parts"] if p["kind"] == "tool-call"}
        in_answer: set[str] = set()
        pending: list[dict[str, Any]] = []
        renamed: list[dict[str, Any]] = []
        for p in parts:
            if p["kind"] != "tool-call":
                renamed.append(p)
                continue
            call_id = p["callId"]
            duplicate = call_id in in_answer
            in_answer.add(call_id)
            n = 2
            while call_id in seen:
                call_id = f"{p['callId']}~{n}"
                n += 1
            seen.add(call_id)
            pending.append({"callId": call_id, "name": p["name"], "args": p["args"], "duplicate": duplicate})
            renamed.append({**p, "callId": call_id})
        if renamed:
            await self.store_assistant(run, state.message_id, renamed, end.get("providerData"), model)
        return {"kind": "calls", "calls": pending} if pending else {"kind": "answer"}

    async def store_assistant(self, run: Run, id_: str, parts: list[dict[str, Any]], provider_data: Any, model: dict[str, Any]) -> None:
        if await self.not_ours(run):
            return
        await self.deps.store.messages.append({
            "id": id_, "conversationId": run.conversation_id, "role": "assistant", "parts": parts,
            **({"providerData": {"type": model["provider"].type, "data": provider_data}} if provider_data is not None else {}), "createdAt": self.stamp(),
        })

    async def stream(self, run: Run, model: dict[str, Any], request: dict[str, Any], state: StreamState, used_before: int) -> None:
        """One try of the call: forwards the text and reasoning as events, collects the parts, the usage and the end.  Silence past the idle timeout is a failure."""
        state.parts = []
        state.ended = None
        if run.controller.is_set() or self.halted(run):
            return
        signal = asyncio.Event()
        watchers = [asyncio.ensure_future(_when_set(run.controller, signal)), asyncio.ensure_future(_when_set(run.halt, signal))]
        iterator = model["provider"].chat(request, model["connection"], signal).__aiter__()
        try:
            while True:
                try:
                    event = await self.next_within(iterator, signal)
                except StopAsyncIteration:
                    return
                if run.controller.is_set() or self.halted(run):
                    return
                await self.take(run, state, event, used_before)
                if state.ended is not None:
                    return
        finally:
            for w in watchers:
                w.cancel()
            # A generator that is blocked cannot be closed; set the signal and let it go
            signal.set()
            close = getattr(iterator, "aclose", None)
            if close is not None:
                self._track(_quiet_close(close()))

    async def next_within(self, iterator: Any, signal: asyncio.Event) -> Any:
        """The next event of the provider, or a ``ProviderTimeout`` when none comes in time.  Raises ``StopAsyncIteration`` at the end."""
        pending = asyncio.ensure_future(iterator.__anext__())
        stopped = asyncio.ensure_future(signal.wait())
        try:
            done, _ = await asyncio.wait({pending, stopped}, timeout=self.idle_timeout_ms / 1000, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            pending.cancel()
            stopped.cancel()
            raise
        if pending in done:
            stopped.cancel()
            return pending.result()
        # The stop (or the shutdown) won the race, or the provider said nothing in time: cancel the read, the counterpart of aborting the fetch
        pending.cancel()
        stopped.cancel()
        if stopped in done:
            raise StopAsyncIteration
        signal.set()
        raise ProviderTimeout()

    async def take(self, run: Run, state: StreamState, event: dict[str, Any], used_before: int) -> None:
        if run.lost:
            return
        kind = event.get("type")
        if kind in ("text", "reasoning"):
            delta = event.get("delta")
            if not delta:
                return
            # The first thing a call shows is the moment to be sure the conversation is still this copy's
            if not state.forwarded and await self.not_ours(run):
                return
            if state.parts and state.parts[-1]["kind"] == kind:
                state.parts[-1]["text"] += delta
            else:
                state.parts.append({"kind": kind, "text": delta})
            state.forwarded = True
            await self.emit(run.conversation_id, kind, {"messageId": state.message_id, "delta": delta})
        elif kind == "tool-call":
            state.parts.append({"kind": "tool-call", "callId": str(event["callId"]), "name": str(event["name"]), "args": event.get("args")})
            state.forwarded = True
        elif kind == "usage":
            u = state.usage or {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
            for key in ("input", "output", "cacheRead", "cacheWrite"):
                u[key] += event.get(key) or 0
            state.usage = u
            state.forwarded = True
            await self.emit(run.conversation_id, "usage", {**u, "usedToday": used_before + billable_tokens(u), "dailyLimit": self.deps.settings()["dailyTokensPerUser"]})
        elif kind == "end":
            state.ended = {"reason": event["reason"], "message": event.get("message"), "providerData": event.get("providerData")}

    async def record_usage(self, run: Run, model: dict[str, Any], state: StreamState) -> None:
        """One usage row per model call, and the totals of the conversation."""
        if state.usage is None:
            return
        u = state.usage
        prices = (model["capabilities"] or {}).get("prices")
        await self.deps.store.usage.add({
            "userId": run.user_id, "conversationId": run.conversation_id, "purpose": "assistant", "providerType": model["provider"].type, "model": self.deps.settings()["model"], **u,
            **({"cost": (u["input"] * prices["input"] + u["output"] * prices["output"] + u["cacheRead"] * _price(prices, "cacheRead")
                         + u["cacheWrite"] * _price(prices, "cacheWrite")) / 1_000_000} if prices else {}),
            "at": self.stamp(),
        })
        conversation = await self.deps.store.conversations.get(run.conversation_id)
        if conversation:
            t = conversation["tokens"]
            await self.deps.store.conversations.update(run.conversation_id, {"tokens": {key: t[key] + u[key] for key in ("input", "output", "cacheRead", "cacheWrite")}}, self.owner())

    async def sleep(self, run: Run, ms: float) -> None:
        """A pause that ends early when the turn is stopped."""
        waits = [asyncio.ensure_future(run.controller.wait()), asyncio.ensure_future(run.halt.wait())]
        try:
            await asyncio.wait(waits, timeout=ms / 1000, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waits:
                w.cancel()

    async def build_request(self, run: Run, model: dict[str, Any], stored: list[dict[str, Any]], conversation: dict[str, Any], squeeze: Optional[dict[str, bool]] = None) -> dict[str, Any]:
        """The request of a model call: the instructions, the history (summarised when it is too big) and the tools.  ``squeeze``: the provider said it was too long;
        its ``changed`` is set when a summary made the request smaller."""
        settings = self.deps.settings()
        last_user = next((m for m in reversed(stored) if m["role"] == "user"), None)
        context = last_user.get("context") if last_user else None
        page = (context or {}).get("page")
        visible = await self.visible_tools(run)
        selected = select_tools(visible=visible, builtin=BUILTIN_TOOLS, page_plugin=page["plugin"] if page else None, loaded=conversation["loadedTools"])
        run.listed = {t["name"] for t in selected}
        last_text = " ".join(p["text"] if p["kind"] == "text" else "" for p in last_user["parts"]).strip() if last_user else ""
        topic = pick_guide_topic(last_text, self.guide) if last_text else None
        areas = tool_areas(visible)
        make = self.deps.instructions or build_instructions
        tools = [{"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]} for t in selected]
        server = None
        if self.deps.server_info is not None:
            try:
                server = self.deps.server_info(self.caller_of(run))
                if asyncio.iscoroutine(server) or isinstance(server, asyncio.Future):
                    server = await server
            except Exception:  # noqa: BLE001
                server = None
        system = make({"server": server or NO_SERVER, "person": {"name": self.caller_of(run)["userName"], "language": (context or {}).get("language") or "en"},
                       **({"toolAreas": areas} if areas else {}), **({"context": context} if context else {}), "extra": settings["instructions"],
                       **({"guide": {"topic": topic["topic"], "text": topic["text"]}} if topic else {})})
        capabilities = model["capabilities"] or {}
        request: dict[str, Any] = {"model": settings["model"], "system": system, "messages": to_model_messages(stored, model["provider"].type), "tools": tools,
                                   "maxOutputTokens": min(capabilities.get("maxOutput") or 4096, MAX_OUTPUT_TOKENS)}
        if self.deps.completion is not None:
            fitted = await self.fit_summary(run, model, stored, conversation, estimate_tokens(len(system) + len(json.dumps(tools, separators=(",", ":"), ensure_ascii=False))), squeeze is not None)
            if fitted is not None:
                request["messages"] = fitted["messages"]
                if squeeze is not None:
                    squeeze["changed"] = fitted.get("summaryUpTo") != conversation.get("summaryUpTo")
        # The call after an empty answer: the note is only sent, never stored or shown
        if run.nudging:
            request["messages"] = [*request["messages"], {"role": "user", "parts": [{"kind": "text", "text": SENTENCES["writeAnswer"]}]}]
        if settings.get("effort") and capabilities.get("reasoning"):
            request["effort"] = settings["effort"]
        return request

    async def fit_summary(self, run: Run, model: dict[str, Any], stored: list[dict[str, Any]], conversation: dict[str, Any], overhead_tokens: int, force: bool) -> Optional[dict[str, Any]]:
        """The history for the call, with the oldest turns summarised (and the summary stored) when it is too big for the model; ``None`` when that failed."""
        completion = self.deps.completion

        async def summarise(text: str) -> str:
            return (await completion.generate(purpose="summary", user_id=run.user_id, conversation_id=run.conversation_id, which="small", system=SUMMARY_SYSTEM,
                                              messages=[{"role": "user", "parts": [{"kind": "text", "text": text}]}], max_output_tokens=1500, signal=run.controller))["text"]

        try:
            fitted = await fit_history(messages=stored, summary=conversation.get("summary"), summary_up_to=conversation.get("summaryUpTo"),
                                       context_window=(model["capabilities"] or UNKNOWN_CAPABILITIES)["contextWindow"], summarise=summarise, provider_type=model["provider"].type,
                                       overhead_tokens=overhead_tokens, force=force)
            if fitted.get("summaryUpTo") is not None and fitted["summaryUpTo"] != conversation.get("summaryUpTo"):
                await self.deps.store.conversations.update(run.conversation_id, {"summary": fitted["summary"], "summaryUpTo": fitted["summaryUpTo"]}, self.owner())
            return fitted
        except Exception as error:  # noqa: BLE001
            # No summary (a budget, a provider that fails): the call goes on with the whole history and the provider may refuse it
            self._debug(f"ai: the history of conversation {run.conversation_id} could not be summarised: {error}")
            return None

    # ---- step 4: the calls --------------------------------------------------------------------------------------------------------------------------

    async def run_calls(self, run: Run, calls: list[dict[str, Any]]) -> None:
        for call in calls:
            if run.controller.is_set() or self.halted(run):
                return
            # The person as they are now, and the tools they may still use: a permission lost between two calls is lost for the next
            await self.refresh(run)
            await self.handle_call(run, call, await self.visible_tools(run))

    async def handle_call(self, run: Run, call: dict[str, Any], visible: list[AiToolInfo]) -> None:
        """One call: refuse it, run it or ask for it, in the order of section 4.3 and 5.1."""
        if await self.not_ours(run):
            return
        settings = self.deps.settings()
        name = call["name"]
        builtin = name in BUILTIN_NAMES
        info = next((t for t in (BUILTIN_TOOLS if builtin else visible) if t["name"] == name), None)

        async def refuse(text: str, args: Any, own: bool = True) -> None:
            # ``own``: the refusal is the call's own failure (the same call fails the same way again), so the turn remembers it
            if own:
                self.remember_failure(run, name, args, {"text": text, "isError": True})
            await self.emit(run.conversation_id, "tool-call", {"callId": call["callId"], "name": name, "title": title_of(info["description"]) if info else "", "args": redact_deep(args), "class": "read"})
            await store_result(self, run, call["callId"], {"text": text, "isError": True})

        if call["duplicate"]:
            return await refuse(SENTENCES["duplicate"], call["args"], False)
        # The same call that failed earlier in this turn, whatever made it fail, is not run again (nor asked about)
        earlier = run.failed.get(_call_key(name, call["args"]))
        if earlier is not None:
            return await refuse(SENTENCES["repeatedCall"].replace("{error}", earlier), call["args"], False)
        if info is None:
            return await refuse(SENTENCES["unknownTool"], call["args"])
        # A visible tool the model was not given in this step (the provider passed the call through): load it and have the model call it again
        if not builtin and run.listed is not None and name not in run.listed:
            if not await self.not_ours(run):
                await self.load_tools(run.conversation_id, [name])
            return await refuse(SENTENCES["toolLoaded"].replace("{name}", name), call["args"], False)
        if not is_plain_object(call["args"]):
            return await refuse(SENTENCES["notAnObject"], call["args"])
        args = call["args"]
        if targets_own_settings(name, args):
            return await refuse(OWN_SETTINGS_MESSAGE, args)
        caller = self.caller_of(run)
        if not builtin:
            try:
                invalid = await self.deps.tools.validate(caller, name, args)
            except Exception as error:  # noqa: BLE001
                invalid = str(error)
            if invalid:
                return await refuse(f"Invalid arguments for tool {name}: {invalid}", args)
        if builtin:
            cls = "read"
        else:
            try:
                cls = await self.deps.tools.classify(caller, name, args)
            except Exception:  # noqa: BLE001
                cls = "destructive"
        conversation = await self.deps.store.conversations.get(run.conversation_id)
        decision = decide_approval(tool=name, cls=cls, always_ask=settings["alwaysAsk"], grants=conversation["grants"])
        await self.emit(run.conversation_id, "tool-call", {"callId": call["callId"], "name": name, "title": title_of(info["description"]), "args": redact_deep(args), "class": cls})
        if decision["action"] == "run":
            raw = await self.execute(run, name, args, visible)
            if run.abandoned:
                return
            self.remember_failure(run, name, args, raw)
            self.forget_failures_after_change(run, cls, raw)
            await store_result(self, run, call["callId"], raw)
            return
        await self.ask_approval(run, call, args, cls, decision["canGrant"], builtin)

    async def ask_approval(self, run: Run, call: dict[str, Any], args: dict[str, Any], cls: str, can_grant: bool, builtin: bool) -> None:
        """Creates the approval with its preview (a failing preview is shown as its error and does not block it) and announces it."""
        preview: Optional[list[Any]] = None
        if not builtin:
            try:
                shown = await self.deps.tools.preview(self.caller_of(run), call["name"], args, run.controller)
                preview = shown["blocks"] if shown else None
            except Exception as error:  # noqa: BLE001
                preview = [{"type": "callout", "tone": "danger", "value": f"The preview failed: {error}"}]
        if await self.not_ours(run):
            return
        approval: dict[str, Any] = {"id": str(uuid.uuid4()), "conversationId": run.conversation_id, "callId": call["callId"], "tool": call["name"], "args": args,
                                    "argsHash": args_hash(args), "class": cls, **({"preview": redact_deep(json_safe(preview))} if preview else {}), "status": "pending"}
        await self.deps.store.approvals.create(approval)
        await self.emit(run.conversation_id, "approval", approval_view(approval, can_grant))

    async def execute(self, run: Run, name: str, args: dict[str, Any], visible: list[AiToolInfo]) -> dict[str, Any]:
        """Runs a tool: a built-in in process, a server tool through the tool service as the person, marked with the origin of the assistant."""
        if name in BUILTIN_NAMES:
            result = run_builtin(name, args, visible=visible, guide=self.guide)
            if result.get("loaded") and not await self.not_ours(run):
                await self.load_tools(run.conversation_id, result["loaded"])
            return {"text": result["text"], "isError": result["isError"]}
        if not any(t["name"] == name for t in visible):
            return {"text": SENTENCES["unknownTool"], "isError": True}
        try:
            return await self.deps.tools.call(self.caller_of(run), name, args, signal=run.controller, origin={"kind": "ai", "id": run.conversation_id})
        except Exception as error:  # noqa: BLE001
            # A tool the person may no longer use is not a tool for them
            return {"text": SENTENCES["unknownTool"] if type(error).__name__ == "QdToolNotFoundError" else f"Error executing tool: {error}", "isError": True}

    @staticmethod
    def remember_failure(run: Run, name: str, args: Any, raw: dict[str, Any]) -> None:
        """A call that ended in an error (its own, or a refusal of it: arguments, unknown tool) is remembered for the rest of the turn (the first 500 characters
        of the error).  A stop or a cancel is not the failure of the call."""
        if not raw["isError"] or run.controller.is_set():
            return
        run.failed[_call_key(name, args)] = raw["text"][:500]

    @staticmethod
    def forget_failures_after_change(run: Run, cls: str, raw: dict[str, Any]) -> None:
        """A call that ran and succeeded and is not a read changed something: what failed earlier in the turn may work now, so the turn forgets its failures."""
        if not raw["isError"] and cls != "read":
            run.failed.clear()

    async def preload_tools(self, run: Run) -> None:
        """Before the first model step of a turn, on a server with more tools than are listed: the tools the request needs (the ones the guide topic names, the
        feature tools of an area the message names, the best ranked matches: ``preload_names``) are loaded as a ``tools_search`` would.  Nothing is shown and no event is written."""
        try:
            visible = await self.visible_tools(run)
            if len(visible) <= MAX_LISTED_TOOLS:
                return
            last = next((m for m in reversed(await self.deps.store.messages.all(run.conversation_id)) if m["role"] == "user"), None)
            text = " ".join(p["text"] if p["kind"] == "text" else "" for p in last["parts"]).strip() if last else ""
            if not text:
                return
            found = preload_names(text, visible, self.guide)
            if found and not await self.not_ours(run):
                await self.load_tools(run.conversation_id, found, merge_preloaded)
        except Exception as error:  # noqa: BLE001
            self._debug(f"ai: the tools for the request of conversation {run.conversation_id} were not loaded: {error}")

    async def load_tools(self, conversation_id: str, found: list[str], merge: Any = merge_loaded) -> None:
        conversation = await self.deps.store.conversations.get(conversation_id)
        await self.deps.store.conversations.update(conversation_id, {"loadedTools": merge(conversation["loadedTools"], found)})

    # ---- approvals that were decided ----------------------------------------------------------------------------------------------------------------

    async def settle_decided(self, run: Run) -> None:
        """Gives every call whose approval was decided its result, in the order of the calls: an approved one runs with the arguments the person
        approved (the edited ones, with a note for the model), a denied one gets the person's refusal."""
        stored = await self.deps.store.messages.all(run.conversation_id)
        answered = {m["result"]["callId"] for m in stored if m["role"] == "tool" and m.get("result")}
        approvals = await self.deps.store.approvals.list(run.conversation_id)
        for message in stored:
            if message["role"] != "assistant":
                continue
            for part in message["parts"]:
                # After a stop or a shutdown no approved call runs (the turn that follows closes the open ones)
                if run.controller.is_set() or self.halted(run):
                    return
                if part["kind"] != "tool-call" or part["callId"] in answered:
                    continue
                approval = next((a for a in approvals if a["callId"] == part["callId"] and a["status"] in ("approved", "denied")), None)
                if approval is None:
                    continue
                if approval["status"] == "denied":
                    reason = approval.get("reason")
                    await store_result(self, run, part["callId"], {"text": f"{SENTENCES['declined']} Reason: {reason}" if reason else SENTENCES["declined"], "isError": True})
                    continue
                raw = await self.run_approved(run, approval)
                if run.abandoned:
                    return
                self.remember_failure(run, approval["tool"], approval["args"], raw)
                self.forget_failures_after_change(run, approval["class"], raw)
                changed = approval["argsHash"] != args_hash(part["args"] if is_plain_object(part["args"]) else {})
                if changed:
                    raw = {**raw, "text": f"[The person changed the arguments before approving. The call ran with: {json.dumps(approval['args'], separators=(',', ':'), ensure_ascii=False)}]\n{raw['text']}"}
                await store_result(self, run, part["callId"], raw)

    async def run_approved(self, run: Run, approval: dict[str, Any]) -> dict[str, Any]:
        """Runs an approved call as the person is now: a tool that is gone or no longer theirs is ``Unknown tool``, arguments the tool's schema no longer
        takes are an error naming the problem, and in both cases nothing runs and the turn goes on."""
        await self.refresh(run)
        if targets_own_settings(approval["tool"], approval["args"]):
            return {"text": OWN_SETTINGS_MESSAGE, "isError": True}
        visible = await self.visible_tools(run)
        if approval["tool"] not in BUILTIN_NAMES:
            if not any(t["name"] == approval["tool"] for t in visible):
                return {"text": SENTENCES["unknownTool"], "isError": True}
            try:
                invalid = await self.deps.tools.validate(self.caller_of(run), approval["tool"], approval["args"])
            except Exception as error:  # noqa: BLE001
                invalid = str(error)
            if invalid:
                return {"text": f"Invalid arguments for tool {approval['tool']}: {invalid}", "isError": True}
        return await self.execute(run, approval["tool"], approval["args"], visible)


async def _nothing() -> None:
    return None


async def _quiet_close(coro: Awaitable[Any]) -> None:
    try:
        await coro
    except BaseException:  # noqa: BLE001
        pass

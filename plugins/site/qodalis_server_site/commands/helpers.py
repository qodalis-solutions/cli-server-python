"""What the commands of ``site`` share (the Node plugin's ``commands/helpers.ts``): the calling user, the words of a line as targets and ``key=value`` pairs,
paging, targets by id / name / address, structured values (``--json`` / ``--file``), the ``--yes`` guard and the processors made from a definition."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    QdPaging,
    get_positionals,
    has_qd_permission,
)

from ..bundle import canonical_json
from ..media_files import error_kind, file_error_info
from ..model import SiteError
from ..service import SiteService
from ..service_base import SYSTEM_CALLER, SiteCaller, explorer_caller, not_found_with_list

Json = dict[str, Any]

#: An id of the plugin (a ULID): a target that looks like one is taken as an id.
ID_LIKE = re.compile(r"[0-9A-Z]{26}")
CLIENT_RENDER = "this server does not render sites: publish from the Console or with `site-engine publish`"


def terminal_caller() -> SiteCaller:
    """The caller of the terminal command being run: the signed-in user, or (a server without sign-in) one who may do everything."""
    try:
        from qodalis_server import get_qd_caller  # the server package, optional here
    except ImportError:
        return SYSTEM_CALLER
    caller = get_qd_caller()
    if caller is None:
        return SYSTEM_CALLER
    permissions = caller.permissions
    return SiteCaller(name=caller.user_name, user_id=caller.user_id, signed_in=True, can=lambda p: has_qd_permission(permissions, p),
                      explorer=explorer_caller(caller.user_id, caller.user_name, lambda p: has_qd_permission(permissions, p)))


def error_text(err: BaseException) -> str:
    return err.message if isinstance(err, SiteError) else str(err)


def _param(name: str, description: str, kind: str = "string", aliases: Optional[list[str]] = None) -> CliCommandParameterDescriptor:
    return CliCommandParameterDescriptor(name, description, False, kind, aliases)


json_out_param = _param("json", "Print the result as JSON", "boolean")
json_in_param = _param("json", "The value as JSON text, what `show --json` prints")
file_param = _param("file", "The value as a JSON file of Files (needs files:read), what `show --json` prints")
yes_param = _param("yes", "Do it; without it the command only says what it would do", "boolean", ["y"])
revision_param = _param("revision", "The revision the change is based on (default: the current one, the last writer wins)", "number")
paging_params = [*QdPaging.parameters(20), _param("page", "Page number, from 1 (instead of --skip)", "number"), _param("size", "Rows per page, 1 to 100 (instead of --take)", "number")]


def q_param(what: str) -> CliCommandParameterDescriptor:
    return _param("q", f"Part of {what}")


def _truthy(value: Any) -> bool:
    return value is True or value == "true"


@dataclass
class Ctx:
    """What a command works with: the service, the output, the line as words and ``key=value`` pairs, the caller."""

    service: SiteService
    out: CliOutput
    command: CliProcessCommand
    caller: SiteCaller
    #: The words that are not ``key=value`` pairs: the targets and other values.
    plain: list[str] = field(default_factory=list)
    #: The ``key=value`` words, in order.
    pairs: list[tuple[str, str]] = field(default_factory=list)
    #: ``--json`` was given as a flag (an output command).
    wants_json: bool = False
    #: ``--yes`` or ``-y``.
    yes: bool = False

    @property
    def args(self) -> dict[str, Any]:
        return self.command.args or {}


def make_ctx(service: SiteService, out: CliOutput, command: CliProcessCommand, structured_input: bool) -> Ctx:
    plain: list[str] = []
    pairs: list[tuple[str, str]] = []
    for word in get_positionals(command) or []:
        eq = word.find("=")
        if eq > 0 and re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", word[:eq]):
            pairs.append((word[:eq], word[eq + 1:]))
        else:
            plain.append(word)
    args = command.args or {}
    flag_json = args.get("json")
    # `--json` takes the next word as its value in some parsers: for an output command that word was a target
    if not structured_input and isinstance(flag_json, str) and flag_json != "true" and not plain:
        plain.append(flag_json)
    wants = not structured_input and flag_json is not None and flag_json is not False and flag_json != "false"
    return Ctx(service, out, command, terminal_caller(), plain, pairs, wants, _truthy(args.get("yes")) or _truthy(args.get("y")))


def arg(c: Ctx, name: str) -> Optional[str]:
    value = c.args.get(name)
    return None if value is None or isinstance(value, bool) else str(value)


def need(c: Ctx, index: int, usage: str) -> str:
    """The target word at ``index``; the usage text when it is missing."""
    if index >= len(c.plain) or not c.plain[index]:
        raise SiteError(f"usage: {usage}", 400, None, "usage")
    return c.plain[index]


def confirmed(c: Ctx, what: str) -> bool:
    """``--yes`` guard: False (and a note) when the command was not told to go ahead."""
    if c.yes:
        return True
    c.out.warning(f"Would {what}. Nothing was changed: run it again with --yes.")
    return False


def print_json(c: Ctx, value: Any) -> None:
    c.out.text(json.dumps(value, indent=2, ensure_ascii=False))


# ------------------------------------------------------------------ paging and lists

def _whole(text: str) -> Optional[int]:
    try:
        n = float(text)
    except ValueError:
        return None
    return int(n) if n == int(n) else None


def paging(c: Ctx) -> tuple[dict[str, int], dict[str, int]]:
    """``(page, query)``: ``{skip, take}`` for the table and ``{page, size}`` for the service."""
    size, page_number = arg(c, "size"), arg(c, "page")
    if size is not None or page_number is not None:
        take = 20 if size is None else _whole(size)
        n = 1 if page_number is None else _whole(page_number)
        if take is None or take < 1 or take > 100:
            raise SiteError("size must be a whole number from 1 to 100", 400, "size")
        if n is None or n < 1:
            raise SiteError("page must be a whole number of at least 1", 400, "page")
        return {"skip": (n - 1) * take, "take": take}, {"page": str(n), "size": str(take)}
    page = QdPaging.from_command(c.command, 20)
    take = min(page.take, 100)
    return {"skip": page.skip, "take": take}, {"page": str(page.skip // take + 1), "size": str(take)}


def print_list(c: Ctx, result: Json, empty: str, columns: list, row: Callable[[Any], list], row_command: Optional[Callable[[Any], str]] = None) -> None:
    """Writes a paged list as a table (or the route's JSON with ``--json``, or the empty message)."""
    page, _ = paging(c)
    if c.wants_json:
        return print_json(c, {"items": result["items"], "total": result["total"]})
    if not result["items"]:
        return c.out.info(empty)
    c.out.table([row(i) for i in result["items"]], columns, page=page, total=result["total"],
                **({"row_command": [row_command(i) for i in result["items"]]} if row_command else {}))


async def all_pages(read: Callable[[Json], Awaitable[Json]]) -> list[Json]:
    """Every item of a paged list (the lists answer at most 100 a page)."""
    out: list[Json] = []
    for page in range(1, 1000):
        result = await read({"page": str(page), "size": "100"})
        out.extend(result["items"])
        if len(out) >= result["total"] or not result["items"]:
            break
    return out


# ------------------------------------------------------------------ targets

def _candidates(items: list, label: Callable[[Any], str]) -> str:
    return "; ".join(label(i) for i in items)


async def resolve_site(c: Ctx, ref: str) -> Json:
    """A site by id, name or address (path prefix, host, base URL); several matches are an error that lists them."""
    sites = await all_pages(lambda q: c.service.list_sites(q))
    by_id = next((s for s in sites if s["id"] == ref), None)
    if by_id:
        return by_id
    tiers = [
        [s for s in sites if s["name"] == ref],
        [s for s in sites if s["name"].lower() == ref.lower()],
        [s for s in sites if ref in (s["pathPrefix"], s["baseUrl"]) or ref in s["hosts"] or any(f"{h}{s['pathPrefix']}" == ref for h in s["hosts"])],
    ]
    for tier in tiers:
        if len(tier) == 1:
            return tier[0]
        if len(tier) > 1:
            listed = _candidates(tier, lambda s: f"{s['name']} ({s['id']})")
            raise SiteError(f'"{ref}" names more than one site: {listed}; use the id', 409, None, "ambiguous")
    listed = [{"id": s["id"], "name": s["name"]} for s in sites] if c.caller.can("site:read") else []
    raise SiteError(not_found_with_list("site", ref, "sites", listed), 404)


async def resolve_page(c: Ctx, ref: str) -> Json:
    """A page by id, or ``<site>:<path>`` (the site by id, name or address)."""
    if ID_LIKE.fullmatch(ref):
        return await c.service.get_page(ref)
    colon = ref.rfind(":")
    if colon <= 0:
        raise SiteError(f"page not found: {ref} (name a page by its id or as <site>:<path>, like shop:/about)", 404)
    site = await resolve_site(c, ref[:colon])
    path = ref[colon + 1:]
    found = await c.service.find_page(site["id"], path if path.startswith("/") else f"/{path}")
    if not found:
        raise SiteError(f"page not found: {path} in {site['name']}", 404)
    return await c.service.get_page(found["id"])


async def resolve_named(c: Ctx, ref: str, what: str, read: Callable[[str, Json], Awaitable[Json]], get: Callable[[str], Awaitable[Json]],
                        label: Optional[Callable[[Json], str]] = None) -> Json:
    """An id, or ``<site>:<name>`` in the list the ``list`` reads for the site (parts, menus, forms: by name; media: by path or file name)."""
    label = label or (lambda i: f"{i.get('name')} ({i['id']})")
    if ID_LIKE.fullmatch(ref):
        return await get(ref)
    colon = ref.find(":")
    if colon <= 0:
        raise SiteError(f"{what} not found: {ref} (name it by its id or as <site>:<name>)", 404)
    site = await resolve_site(c, ref[:colon])
    name = ref[colon + 1:]
    items = await all_pages(lambda q: read(site["id"], q))
    hits = [i for i in items if i.get("name") == name or i.get("path") == name]
    found = hits or [i for i in items if (i.get("name") or "").lower() == name.lower()]
    if len(found) == 1:
        return await get(found[0]["id"])
    if len(found) > 1:
        raise SiteError(f'"{name}" names more than one {what} of {site["name"]}: {_candidates(found, label)}; use the id', 409, None, "ambiguous")
    if what == "form" and items:
        raise SiteError(not_found_with_list("form", name, f"forms of {site['name']}", [{"id": i["id"], "name": i.get("name") or i["id"]} for i in items]), 404)
    raise SiteError(f"{what} not found: {name} in {site['name']}", 404)


# ------------------------------------------------------------------ values

#: ``{key: (field, type)}`` with the types ``text``, ``bool``, ``int``, ``list`` and ``nullable``.
KeySpec = dict[str, tuple[str, str]]


def keys_help(allowed: KeySpec) -> str:
    return f"keys: {', '.join(allowed)}"


async def read_pairs(c: Ctx, allowed: KeySpec, resolve: Optional[dict[str, Callable[[str], Awaitable[Optional[str]]]]] = None) -> Json:
    """The ``key=value`` words as a request body; an unknown key is an error naming the allowed ones."""
    body: Json = {}
    for key, raw in c.pairs:
        spec = allowed.get(key)
        if spec is None:
            raise SiteError(f'unknown key "{key}"; the keys are: {", ".join(allowed)}', 400, key, "unknown_key")
        target, kind = spec
        value: Any
        if kind == "bool":
            if raw.lower() not in ("true", "false", "yes", "no", "on", "off"):
                raise SiteError(f"{key} must be true or false", 400, target)
            value = raw.lower() in ("true", "yes", "on")
        elif kind == "int":
            if not re.fullmatch(r"-?\d+", raw):
                raise SiteError(f"{key} must be a whole number", 400, target)
            value = int(raw)
        elif kind == "list":
            value = [] if raw == "" else [x.strip() for x in raw.split(",") if x.strip()]
        elif kind == "nullable":
            value = None if raw in ("", "none") else raw
        else:
            value = raw
        if resolve and key in resolve and isinstance(value, str):
            value = await resolve[key](value)
        dot = target.find(".")
        if dot > 0:
            body[target[:dot]] = {**(body.get(target[:dot]) or {}), target[dot + 1:]: value}
        else:
            body[target] = value
    return body


async def read_json_file(c: Ctx, path: str) -> Any:
    """A JSON file of Files, read with the caller's ``files:read`` (503 when the file service is absent)."""
    files = c.service._file_service()  # type: ignore[attr-defined]
    if files is None:
        raise SiteError("the filesystem plugin is not loaded: --file reads a file of Files; use --json with the text instead", 503, None, "files_unavailable")
    if not c.caller.can("files:read"):
        raise SiteError("forbidden: missing permission files:read", 403)
    try:
        stat = await files.stat(path)
        if stat.type != "file":
            raise SiteError(f"{path} is a folder", 400, "file")
        if stat.size > 4 * 1024 * 1024:
            raise SiteError(f"{path} is larger than 4 MB", 400, "file", "too_large")
        data = await files.read_bytes(path, stat.size)
    except SiteError:
        raise
    except Exception as err:  # noqa: BLE001
        kind = error_kind(err)
        if kind == "not_found":
            raise SiteError(f"file not found: {path}", 404, "file") from None
        if kind == "forbidden":
            raise SiteError(f"forbidden: {path} is outside the folders of Files", 403, "file") from None
        info = file_error_info(err)
        if info and info[0] < 500:
            raise SiteError(info[2], info[0], "file", info[1]) from None
        raise
    try:
        return json.loads(data.decode("utf-8"))
    except ValueError:
        raise SiteError(f"{path} is not valid JSON", 400, "file", "invalid_json") from None


MISSING = object()


async def structured(c: Ctx) -> Any:
    """The structured value of ``--json '<text>'`` or ``--file <path in Files>``; ``MISSING`` when neither is given."""
    text = c.args.get("json")
    file = arg(c, "file")
    has_text = isinstance(text, str) and text != "true"
    if has_text and file:
        raise SiteError("give --json or --file, not both", 400, None, "usage")
    if file:
        return await read_json_file(c, file)
    if has_text:
        try:
            return json.loads(text)
        except ValueError as err:
            raise SiteError(f"--json is not valid JSON: {err}", 400, "json", "invalid_json") from None
    return MISSING


def given_object(value: Any) -> Json:
    """The object of a structured value (``{}`` when none was given); a list or a scalar is an error."""
    if value is MISSING:
        return {}
    if not isinstance(value, dict):
        raise SiteError("the value must be a JSON object", 400, "json")
    return dict(value)


async def require_structured(c: Ctx, usage: str, shape: str = "object") -> Any:
    """The structured value, an error when it is missing or not an object (``array`` for a list)."""
    value = await structured(c)
    if value is MISSING:
        raise SiteError(f"usage: {usage}", 400, None, "usage")
    ok = isinstance(value, list) if shape == "array" else isinstance(value, dict)
    if not ok:
        raise SiteError("the value must be a JSON list" if shape == "array" else "the value must be a JSON object", 400, "json", "invalid_json")
    return value


def unchanged(body: Json, current: Json, keys: list[str]) -> bool:
    """True when every key of ``body`` that ``current`` has already holds the same value (so a set would change nothing)."""
    for key in keys:
        if key not in body:
            continue
        if key == "seo" and isinstance(body.get("seo"), dict):
            if canonical_json({**(current.get("seo") or {}), **body["seo"]}) != canonical_json(current.get("seo")):
                return False
            continue
        if canonical_json(body[key]) != canonical_json(current.get(key)):
            return False
    return True


def revision_of(c: Ctx, body: Json, current: Optional[Json] = None) -> Optional[int]:
    """The revision to send: ``--revision``, else the one in the value, else the current one."""
    flag = arg(c, "revision")
    if flag is not None:
        if not re.fullmatch(r"\d+", flag):
            raise SiteError("revision must be a whole number", 400, "revision")
        return int(flag)
    if isinstance(body.get("revision"), int) and not isinstance(body.get("revision"), bool):
        return body["revision"]
    return (current or {}).get("revision")


# ------------------------------------------------------------------ processors

@dataclass
class CmdDef:
    command: str
    description: str
    usage: str
    example: str
    run: Callable[[Ctx], Awaitable[Optional[int]]]
    example_note: Optional[str] = None
    permission: Optional[str] = None
    parameters: list = field(default_factory=list)
    #: Reads a structured value from ``--json '<text>'`` / ``--file``: ``--json`` is then input, not the output flag.
    input: bool = False


class Cmd(CliCommandProcessor):
    value_required = False

    def __init__(self, service: SiteService, definition: CmdDef) -> None:
        self.service = service
        self.definition = definition
        self._name = definition.command
        self._text = f"{definition.description} ({definition.usage})"
        self._permissions = [definition.permission] if definition.permission else None
        self._parameters = [*definition.parameters, *([json_in_param, file_param] if definition.input else [])]
        self._examples = [CliCommandExample(definition.example, definition.example_note or definition.description)]

    @property
    def command(self) -> str:  # type: ignore[override]
        return self._name

    @property
    def description(self) -> str:  # type: ignore[override]
        return self._text

    @property
    def parameters(self) -> list:  # type: ignore[override]
        return self._parameters

    @property
    def examples(self) -> list:  # type: ignore[override]
        return self._examples

    @property
    def required_permissions(self) -> Optional[list[str]]:  # type: ignore[override]
        return self._permissions

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        try:
            return (await self.definition.run(make_ctx(self.service, out, command, self.definition.input))) or 0
        except Exception as err:  # noqa: BLE001 - shown to the user
            out.error(f"Error: {error_text(err)}")
            return 1


def command(service: SiteService, **kwargs: Any) -> ICliCommandProcessor:
    """A command made from its definition (see :class:`CmdDef`)."""
    return Cmd(service, CmdDef(**kwargs))


class Group(CliCommandProcessor):
    value_required = False
    required_permissions: list[str] = []  # type: ignore[assignment]

    def __init__(self, name: str, description: str, subs: list[ICliCommandProcessor], fallback: Optional[ICliCommandProcessor] = None, example: Optional[str] = None) -> None:
        self._name = name
        self._text = description
        self._subs = subs
        self._fallback = fallback
        self._examples: list = []
        if example:
            self._examples = [CliCommandExample(example, description)]

    @property
    def command(self) -> str:  # type: ignore[override]
        return self._name

    @property
    def description(self) -> str:  # type: ignore[override]
        return self._text

    @property
    def examples(self) -> list:  # type: ignore[override]
        return self._examples

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._subs

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        if self._fallback is not None:
            return await self._fallback.handle_output(command, out) or 0  # type: ignore[attr-defined]
        out.text(self.description)
        out.list([f"{p.command}: {p.description}" for p in self._subs])
        return 0


def group(name: str, description: str, subs: list[ICliCommandProcessor], fallback: Optional[ICliCommandProcessor] = None, example: Optional[str] = None) -> ICliCommandProcessor:
    """A group of sub-commands; a bare group runs ``fallback`` (the list) or lists its sub-commands."""
    return Group(name, description, subs, fallback, example)


def in_site(c: Ctx, site_id: str, what: str, read: Callable[[str, Json], Awaitable[Json]], get: Callable[[str], Awaitable[Json]]) -> Callable[[str], Awaitable[Optional[str]]]:
    """A resolver of a reference inside one site (for ``key=value`` words that name a part, menu or file): an id as it is, ``none`` or empty as null."""
    async def resolve(value: str) -> Optional[str]:
        if value in ("", "none"):
            return None
        if ID_LIKE.fullmatch(value):
            return value
        return (await resolve_named(c, f"{site_id}:{value}", what, read, get))["id"]

    return resolve

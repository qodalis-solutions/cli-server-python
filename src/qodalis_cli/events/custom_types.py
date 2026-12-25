"""Custom event types (contract 3A.2): declared at runtime by an administrator, stored in the config store (provider ``events``, section ``types``)."""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import CliEventDeclaration

from .catalog import CliEventCatalog

CUSTOM_TYPE_PATTERN = re.compile(r"^app:[a-z][a-z0-9-]*(\.[a-z][a-z0-9-]*)*$")
MAX_CUSTOM_TYPES = 200
PROVIDER = "events"
SECTION = "types"
_PERMISSION = re.compile(r"^[a-z][a-z0-9_.*-]*:[a-z0-9_.*-]+$", re.IGNORECASE)


class CustomTypeError(Exception):
    def __init__(self, status: int, code: str, message: str, issues: Optional[list] = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.issues = issues or []


def _audience_of(value: Any) -> Any:
    """``internal``, ``authenticated``, or any other string as a permission (``{"permission"}``)."""
    if value in ("internal", "authenticated"):
        return value
    if isinstance(value, str) and _PERMISSION.match(value):
        return {"permission": value}
    if isinstance(value, dict) and isinstance(value.get("permission"), str) and value["permission"] and len(value) == 1:
        return {"permission": value["permission"]}
    return None


def custom_type_declaration(value: Any, issues: list) -> Optional[CliEventDeclaration]:
    """The declaration of a custom type input, or ``None`` with the problems appended to ``issues`` as ``{"field", "message"}``."""
    body = value if isinstance(value, dict) else {}
    before = len(issues)
    type_ = body.get("type")
    if not isinstance(type_, str) or not CUSTOM_TYPE_PATTERN.match(type_) or len(type_) > 100:
        issues.append({"field": "type", "message": 'type is app:name, lower-case letters, digits, "-" and dots (app:order.paid)'})
    description = body.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > 300:
        issues.append({"field": "description", "message": "description is 1 to 300 characters"})
    audience = _audience_of(body.get("audience"))
    if audience is None:
        issues.append({"field": "audience", "message": "audience is internal, authenticated, or a permission such as orders:read"})
    schema = None
    if "schema" in body and body["schema"] is not None:
        s = body["schema"]
        if not isinstance(s, dict) or not isinstance(s.get("properties"), dict) or len(s["properties"]) > 50:
            issues.append({"field": "schema", "message": 'schema is { type: "object", properties: { name: { type, description } } } with at most 50 fields'})
        else:
            schema = s
    sample = None
    if "sample" in body and body["sample"] is not None:
        if not isinstance(body["sample"], dict):
            issues.append({"field": "sample", "message": "sample is an object"})
        else:
            sample = body["sample"]
    if len(issues) > before:
        return None
    return CliEventDeclaration(
        type=type_, description=description.strip(), group="Custom", audience=audience, publishable=True, schema=schema, sample=sample,
    )


def _declaration_json(decl: CliEventDeclaration) -> dict:
    out: dict[str, Any] = {"type": decl.type, "description": decl.description, "group": decl.group, "audience": decl.audience, "publishable": True}
    if decl.schema is not None:
        out["schema"] = decl.schema
    if decl.sample is not None:
        out["sample"] = decl.sample
    return out


def _same(known: Any, decl: CliEventDeclaration) -> bool:
    return json.dumps([known.description, known.audience, known.schema, known.sample], sort_keys=True, default=str) == json.dumps(
        [decl.description, decl.audience, decl.schema, decl.sample], sort_keys=True, default=str,
    )


class CustomEventTypes:
    def __init__(self, catalog: CliEventCatalog, store: Callable[[], Any], audit: Optional[Callable[[str, str], None]] = None) -> None:
        self._catalog = catalog
        self._store = store
        self._audit = audit
        self._loaded = False
        #: Called after this copy created, changed or deleted a type: the server publishes ``events:types-changed`` so the other copies read the store again.
        self.on_changed: Optional[Callable[[], None]] = None

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    async def load(self) -> None:
        """Reads the stored declarations into the catalog (the store may not be ready at construction) and makes the catalog's custom types equal to
        them: types added, changed or deleted by another copy take effect here (contract 21.1).  Run at start, on ``events:types-changed`` and once a minute."""
        stored = await self._store().read(PROVIDER, SECTION)
        wanted: dict[str, CliEventDeclaration] = {}
        for value in stored.values.values():
            decl = custom_type_declaration(value, [])
            if decl is not None:
                wanted[decl.type] = decl
        for known in self.list():
            if known.type not in wanted:
                self._catalog.remove(known.type)
        for decl in wanted.values():
            known = self._catalog.find(decl.type)
            if known is not None and not known.custom:
                continue
            if known is not None and _same(known, decl):
                continue
            if known is not None:
                self._catalog.remove(decl.type)
            self._catalog.add("custom", [decl], custom=True)
        self._loaded = True

    def list(self) -> list:
        return [e for e in self._catalog.all() if e.custom]

    async def create(self, value: Any, actor: str):
        issues: list = []
        decl = custom_type_declaration(value, issues)
        if decl is None:
            raise CustomTypeError(400, "invalid_type", "invalid event type", issues)
        if self._catalog.find(decl.type) is not None:
            raise CustomTypeError(409, "type_taken", f"{decl.type} is already declared")
        if len(self.list()) >= MAX_CUSTOM_TYPES:
            raise CustomTypeError(400, "invalid_type", f"at most {MAX_CUSTOM_TYPES} custom types", [{"field": "type", "message": f"at most {MAX_CUSTOM_TYPES} custom types"}])
        await self._store().write(PROVIDER, SECTION, {decl.type: _declaration_json(decl)})
        self._catalog.add("custom", [decl], custom=True)
        if self._audit:
            self._audit("events.type.created", f"{actor}: {decl.type}")
        if self.on_changed:
            self.on_changed()
        return self._catalog.find(decl.type)

    async def update(self, type: str, value: Any, actor: str):  # noqa: A002
        known = self._catalog.find(type)
        if known is None or not known.custom:
            raise CustomTypeError(404, "not_found", f"{type} is not a custom type")
        issues: list = []
        decl = custom_type_declaration({**(value if isinstance(value, dict) else {}), "type": type}, issues)
        if decl is None:
            raise CustomTypeError(400, "invalid_type", "invalid event type", issues)
        await self._store().write(PROVIDER, SECTION, {type: _declaration_json(decl)})
        self._catalog.remove(type)
        self._catalog.add("custom", [decl], custom=True)
        if self._audit:
            self._audit("events.type.updated", f"{actor}: {type}")
        if self.on_changed:
            self.on_changed()
        return self._catalog.find(type)

    async def remove(self, type: str, actor: str) -> None:  # noqa: A002
        known = self._catalog.find(type)
        if known is None or not known.custom:
            raise CustomTypeError(404, "not_found", f"{type} is not a custom type")
        await self._store().write(PROVIDER, SECTION, {type: None})
        self._catalog.remove(type)
        if self._audit:
            self._audit("events.type.deleted", f"{actor}: {type}")
        if self.on_changed:
            self.on_changed()

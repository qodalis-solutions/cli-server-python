"""Built-in writable providers: ``cors``, ``mcp`` and ``filesystem``."""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

from ...filesystem.filesystem_options import FileSystemApiOptions

from qodalis_server_abstractions.config import (
    QdConfigSectionDefinition,
    QdConfigSettingDefinition,
    QdConfigValidation,
    QdStoredConfigProvider,
)

#: An origin: ``http(s)://host[:port]`` or ``http(s)://host:*`` (any port), no path.
_ORIGIN = re.compile(r"^https?://[^\s/:?#]+(:(\d{1,5}|\*))?\Z", re.IGNORECASE)

#: How CORS headers are decided (``QdServerOptions.cors``).
CORS_MODES = ["origins", "permissive", "custom", "disabled"]


def invalid_origin(value: Any) -> Optional[str]:
    """The first invalid origin of a list, as an error message."""

    def valid(origin: str) -> bool:
        match = _ORIGIN.match(origin.strip().rstrip("/"))
        port = match.group(2) if match else None
        return match is not None and (port is None or port == "*" or int(port) <= 65535)

    bad = next((o for o in value or [] if not valid(o)), None)
    return f"'{bad}' is not an origin (http(s)://host[:port], or :* for any port)" if bad is not None else None


def create_cors_config_provider(origins: list[str], mode: str) -> QdStoredConfigProvider:
    """``cors``: the allowed origins, changeable at runtime.  ``origins`` is
    the server's live list (CORS in ``origins`` mode, WebSocket upgrades, the
    MCP endpoint, the users plugin's CSRF check): changes replace its items
    in place."""
    initial = list(origins)

    def apply(value: Any) -> None:
        items = [o.strip() for o in (value if isinstance(value, list) else initial)]
        origins[:] = items

    return QdStoredConfigProvider(
        id="cors",
        title="CORS",
        description="Origins allowed to call the server from a browser and to open its WebSockets",
        order=30,
        sections=[QdConfigSectionDefinition(id="cors", title="CORS", settings=[
            QdConfigSettingDefinition(
                key="mode",
                label="Mode",
                description=(
                    "origins: CORS headers for the allowed origins (and same-origin); permissive: any origin; "
                    "custom: the host's cors_origins; disabled: none"
                ),
                type="enum",
                mutable=False,
                default=mode,
                validation=QdConfigValidation(options=list(CORS_MODES)),
            ),
            QdConfigSettingDefinition(
                key="allowedOrigins",
                label="Allowed origins",
                description=(
                    "Exact origins (http://host:port; http://host:* for any port). Used for CORS in origins mode, "
                    "WebSocket upgrades, the MCP endpoint and CSRF checks"
                ),
                type="string[]",
                default=initial,
                editor="origins",
                validate=invalid_origin,
                apply=apply,
            ),
        ])],
    )


_TOOL_PATTERN = QdConfigValidation(pattern="^[a-z0-9_*-]{1,64}$")


def create_mcp_config_provider(options: Any, path: str) -> QdStoredConfigProvider:
    """``mcp``: the MCP endpoint's tool lists, instructions and read-only
    mode, changeable at runtime (``options`` is the endpoint's live
    ``QdMcpOptions``).  Read-only when MCP is off."""
    enabled = options is not None
    tools = list(options.tools) if enabled and options.tools else []
    exclude = list(options.exclude) if enabled and options.exclude else []
    instructions = (options.instructions or "") if enabled else ""
    read_only = bool(options.read_only) if enabled else False

    def setter(attr: str, convert: Callable[[Any], Any]) -> Callable[[Any], None]:
        def apply(value: Any) -> None:
            if options is not None:
                setattr(options, attr, convert(value))
        return apply

    def as_list(value: Any) -> Optional[list[str]]:
        return list(value) if isinstance(value, list) and value else None

    return QdStoredConfigProvider(
        id="mcp",
        title="MCP",
        description="The MCP endpoint: which tools AI clients see",
        order=40,
        sections=[QdConfigSectionDefinition(id="mcp", title="MCP endpoint", settings=[
            QdConfigSettingDefinition(
                key="enabled", label="Enabled", description="The MCP endpoint is served (QdServerOptions.mcp)",
                type="boolean", mutable=False, requires_restart=True, default=enabled,
            ),
            QdConfigSettingDefinition(
                key="path", label="Path", description="Where the endpoint is served",
                type="string", mutable=False, default=path,
            ),
            QdConfigSettingDefinition(
                key="tools", label="Allowed tools",
                description="Allow-list of tool names (a trailing * matches a prefix); empty: every tool",
                type="string[]", default=tools, editor="tags", mutable=enabled, choices={"provider": "mcp-tools", "allowCustom": True},
                validation=_TOOL_PATTERN, apply=setter("tools", as_list),
            ),
            QdConfigSettingDefinition(
                key="exclude", label="Excluded tools",
                description="Deny-list of tool names, applied after the allow-list",
                type="string[]", default=exclude, editor="tags", mutable=enabled, choices={"provider": "mcp-tools", "allowCustom": True},
                validation=_TOOL_PATTERN, apply=setter("exclude", as_list),
            ),
            QdConfigSettingDefinition(
                key="instructions", label="Instructions", description="Returned to clients by initialize",
                type="string", default=instructions, editor="textarea", mutable=enabled,
                validation=QdConfigValidation(max=4000),
                apply=setter("instructions", lambda v: v if isinstance(v, str) and v else None),
            ),
            QdConfigSettingDefinition(
                key="readOnly", label="Read-only",
                description="Only tools annotated read-only (readOnlyHint) are listed and callable",
                type="boolean", default=read_only, mutable=enabled,
                apply=setter("read_only", lambda v: v is True),
            ),
        ])],
    )


#: The largest upload limit the ``filesystem`` provider accepts (10 GiB).
MAX_UPLOAD_LIMIT = 10 * 1024 * 1024 * 1024

#: The live limits of the filesystem API (read per request; called, it answers the upload limit as it did before the API had more).
FileSystemApiLimits = FileSystemApiOptions


def create_filesystem_config_provider(
    storage: str, limits: FileSystemApiLimits, roots: Optional[list[str]],
) -> QdStoredConfigProvider:
    """``filesystem``: the filesystem API.  The limits change at runtime (``limits`` is read per request); the storage and the
    allowed roots are read-only on purpose: widening what the server may read is a deployment decision, not a form field."""

    def whole(value: Any) -> Optional[str]:
        return None if isinstance(value, int) or (isinstance(value, float) and value.is_integer()) else (
            "must be a whole number"
        )

    def limit(key: str, attribute: str, label: str, description: str, low: int, high: int) -> QdConfigSettingDefinition:
        initial = getattr(limits, attribute)

        def apply(value: Any) -> None:
            number = int(value) if isinstance(value, float) and value.is_integer() else value
            setattr(limits, attribute, number if isinstance(number, int) and not isinstance(number, bool) else initial)

        return QdConfigSettingDefinition(
            key=key, label=label, description=description, type="number", default=initial,
            validation=QdConfigValidation(min=low, max=high), validate=whole, apply=apply,
        )

    gib = 1024 * 1024 * 1024
    return QdStoredConfigProvider(
        id="filesystem",
        title="Filesystem",
        description="The filesystem API (/api/qd/fs)",
        order=50,
        sections=[QdConfigSectionDefinition(id="filesystem", title="Filesystem", settings=[
            QdConfigSettingDefinition(
                key="storage", label="Storage", description="The storage provider",
                type="string", mutable=False, default=storage,
            ),
            QdConfigSettingDefinition(
                key="allowedPaths", label="Allowed roots",
                description="Directories the API may access (OS storage); set in code",
                type="string[]", mutable=False, requires_restart=True, default=list(roots or []),
            ),
            limit("maxUploadBytes", "max_upload_bytes", "Upload limit", "Largest file accepted by POST /upload, in bytes", 1, MAX_UPLOAD_LIMIT),
            limit("maxTextBytes", "max_text_bytes", "Text file limit",
                  "Largest text file GET /cat answers (and the Console editor opens), in bytes", 1, gib),
            limit("maxUploadFiles", "max_upload_files", "Files per upload", "Most files in one POST /upload", 1, 1000),
            limit("maxUploadTotalBytes", "max_upload_total_bytes", "Upload total limit",
                  "Largest POST /upload request, all its files together, in bytes (counted while the bytes stream)", 1, 100 * gib),
            limit("maxZipEntries", "max_zip_entries", "Zip entries limit", "Most files and folders in one zip (at most 65 535: the zip writer has no ZIP64)", 1, 65_535),
            limit("maxZipBytes", "max_zip_bytes", "Zip size limit", "Most bytes of the files in one zip (under 4 GiB: the zip writer has no ZIP64)", 1, 4 * gib - 64 * 1024 * 1024),
            limit("maxVisited", "max_visited", "Search entries limit",
                  "Most entries one search looks at before it stops (truncated)", 1, 10_000_000),
            limit("searchTimeoutMs", "search_timeout_ms", "Search time limit", "Longest one search runs, in milliseconds", 100, 600_000),
        ])],
    )
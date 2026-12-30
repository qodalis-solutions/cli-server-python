"""``portal``: the documentation portal in the terminal."""

from __future__ import annotations

import json
from typing import Any, Callable

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliModule,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
)
from qodalis_server_abstractions.config import QdConfigPermissions

from .site_resolver import PORTAL_SITE_SOURCES

#: What ``portal --json`` prints: ``portal.json`` (docs with its page count) and where the site is
#: (``site``: ``path``, ``found``, ``source``, ``dir``).
PortalStatus = dict[str, Any]

PORTAL_BRANDING_HINT = (
    "Change the branding with config set portal.branding.<key> <value> (name, logoUrl, themeMode, footerLinks)."
)

_JSON = CliCommandParameterDescriptor("json", "Print the status as JSON (portal.json and the site)", False, "boolean")


def _flag(command: CliProcessCommand, name: str) -> bool:
    value = (command.args or {}).get(name)
    return value is True or (isinstance(value, str) and value.lower() in ("true", "1", ""))


def format_portal_status(status: PortalStatus) -> str:
    """The status as text (the v1 text before output v2): the mount, the site, the sections and the branding.
    Kept for callers of the package; the command writes :func:`write_portal_status`."""
    site = status["site"]
    lines = [f"Portal: {site['path']}"]
    if site["found"] and site["source"]:
        lines.append(f"Site: found, {PORTAL_SITE_SOURCES[site['source']]} ({site['dir']})")
    else:
        lines.append(
            "Site: not found, the portal is not served (install @qodalis/server-portal or call set_site_dir)"
        )
    docs, api = status.get("docs"), status.get("api")
    if not docs and not api:
        lines.append('Sections: none (the site shows "Nothing published yet")')
    else:
        lines.append("Sections:")
        if docs:
            count = docs.get("pageCount")
            pages = "" if count is None else f", {count} {'page' if count == 1 else 'pages'}"
            lines.append(f"  docs  {docs['title']}{pages} ({docs['pages']})")
        if api:
            lines.append(f"  api   {api['title']} ({api['openapi']})")
    links = ", ".join(f"{l['label']} ({l['url']})" for l in status["footerLinks"]) or "(none)"
    logo = status["logo"]
    if logo is None:
        logo_text = "(none)"
    elif logo.startswith("data:"):
        logo_text = f"{logo[: logo.find(',') + 1]}… ({len(logo)} characters)"
    else:
        logo_text = logo
    lines += [
        "Branding:",
        f"  name         {status['name']}",
        f"  logoUrl      {logo_text}",
        f"  themeMode    {status['theme']['mode']}",
        f"  footerLinks  {links}",
        "",
        PORTAL_BRANDING_HINT,
    ]
    return "\n".join(lines)


def _describe_logo(logo: str | None) -> str:
    """A logo as shown: ``(none)``, a data URL shortened to its header and length, else the URL."""
    if logo is None:
        return "(none)"
    return f"{logo[: logo.find(',') + 1]}… ({len(logo)} characters)" if logo.startswith("data:") else logo


def _describe_links(links: list[dict[str, Any]]) -> str:
    """Footer links as shown: ``Terms (/terms), Blog (/blog)``, ``(none)``."""
    return ", ".join(f"{l['label']} ({l['url']})" for l in links) or "(none)"


def write_portal_status(out: CliOutput, status: PortalStatus) -> None:
    """The status as output v2: a key-value Portal, Site (status found / not found), Source and Directory (when
    found); a callout warning when the site is missing; a heading Sections and a table Section, Title, Pages, URL
    (or an info when there are none); a heading Branding and a key-value name, logoUrl, themeMode, footerLinks; the
    branding hint as an info callout; the action Branding -> ``config get portal.branding``."""
    site = status["site"]
    found = bool(site["found"] and site["source"])
    entries: list[dict[str, Any]] = [
        {"key": "Portal", "value": site["path"]},
        {"key": "Site", "value": "found" if found else "not found", "type": "status",
         "tones": {"found": "success", "not found": "error"}},
    ]
    if found:
        entries += [{"key": "Source", "value": PORTAL_SITE_SOURCES[site["source"]]}, {"key": "Directory", "value": site["dir"]}]
    out.key_value(entries)
    if not found:
        out.callout("warning", "The portal is not served: install @qodalis/server-portal or call set_site_dir.")
    out.heading("Sections", level=2)
    docs, api = status.get("docs"), status.get("api")
    if not docs and not api:
        out.info('No sections: the site shows "Nothing published yet".')
    else:
        rows: list[list[Any]] = []
        if docs:
            rows.append(["docs", docs["title"], docs.get("pageCount"), docs["pages"]])
        if api:
            rows.append(["api", api["title"], None, api["openapi"]])
        out.table(rows, [col.code("Section"), col.text("Title"), col.number("Pages"), col.code("URL", "url")])
    out.heading("Branding", level=2)
    out.key_value([
        {"key": "name", "value": status["name"]},
        {"key": "logoUrl", "value": _describe_logo(status["logo"])},
        {"key": "themeMode", "value": status["theme"]["mode"]},
        {"key": "footerLinks", "value": _describe_links(status["footerLinks"])},
    ])
    out.callout("info", PORTAL_BRANDING_HINT)
    out.actions([{"label": "Branding", "command": "config get portal.branding"}])


class PortalStatusProcessor(CliCommandProcessor):
    command = "status"
    description = "The portal: its path, the site, the sections and the branding"
    parameters = [_JSON]
    examples = [
        CliCommandExample("portal status", "The portal at a glance"),
        CliCommandExample("portal status --json", "portal.json and the site as JSON"),
    ]

    def __init__(self, status: Callable[[], PortalStatus]) -> None:
        self._status = status

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: see :func:`write_portal_status`; ``--json`` the status as before."""
        status = self._status()
        if _flag(command, "json"):
            out.text(json.dumps(status, indent=2, ensure_ascii=False))
        else:
            write_portal_status(out, status)
        return 0


class CliPortalCommandProcessor(CliCommandProcessor):
    """``portal`` (= ``portal status``) ``[--json]``: needs ``config:read`` (it shows the portal's
    settings, as ``config get portal`` does); the portal itself stays public.  Branding is changed
    with ``config set``."""

    command = "portal"
    read_only = True
    description = f"Documentation portal: path, site, sections and branding. {PORTAL_BRANDING_HINT}"
    module = "portal"
    icon = "🌐"
    required_permissions = [QdConfigPermissions.READ]
    parameters = [_JSON]
    examples = [
        CliCommandExample("portal", "The portal at a glance"),
        CliCommandExample("portal --json", "portal.json and the site as JSON"),
        CliCommandExample('config set portal.branding.name "RateBell API"', "Rename the site (no restart)"),
        CliCommandExample("config set portal.branding.themeMode dark", "Open the site in the dark theme"),
    ]

    def __init__(self, status: Callable[[], PortalStatus]) -> None:
        self._status_processor = PortalStatusProcessor(status)
        self._processors: list[ICliCommandProcessor] = [self._status_processor]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._status_processor.handle_output(command, out)


class PortalModule(CliModule):
    """The ``portal`` terminal command, registered by ``mount_plugin``."""

    name = "portal"
    description = "The documentation portal in the terminal: path, site, sections and branding"
    icon = "🌐"

    def __init__(self, processor: CliPortalCommandProcessor, version: str) -> None:
        self._processor = processor
        self._version = version

    @property
    def version(self) -> str:  # type: ignore[override]
        return self._version

    @property
    def processors(self) -> list[ICliCommandProcessor]:  # type: ignore[override]
        return [self._processor]

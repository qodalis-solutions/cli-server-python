"""Flows for Qodalis CLI servers: automations of triggers, conditions and actions drawn as a graph, kept in memory or in a database of the
databases plugin, run by a worker, started by events, schedules or by hand, with an API, a Console page, terminal commands and MCP tools."""

from __future__ import annotations

from .builder import DEFAULT_FLOWS_SETTINGS, PRUNE_JOB_ID, CliFlowsBuilder, CliFlowsPlugin
from .controller import FLOWS_PERMISSION_ENTRIES, FLOWS_PREFIX
from .events import FLOWS_EVENTS
from .memory_store import MemoryFlowsStore
from .sources import FLOW_FILE_EXTENSIONS, FlowSources, flow_directory, flow_files, package_flows, plugin_sources_from_services
from .service import SYSTEM_CALLER, FlowsCaller, FlowsPermissions, FlowsService

__all__ = [
    "FLOW_FILE_EXTENSIONS", "FlowSources", "flow_directory", "flow_files", "package_flows", "plugin_sources_from_services",
    "CliFlowsBuilder", "CliFlowsPlugin", "DEFAULT_FLOWS_SETTINGS", "FLOWS_EVENTS", "FLOWS_PERMISSION_ENTRIES", "FLOWS_PREFIX", "FlowsCaller",
    "FlowsPermissions", "FlowsService", "MemoryFlowsStore", "PRUNE_JOB_ID", "SYSTEM_CALLER",
]

#: The package's icon on the Qodalis Console's plugins page.
__plugin_icon__ = "🔀"

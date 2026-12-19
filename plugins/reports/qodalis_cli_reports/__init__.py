"""Qodalis CLI reports plugin, the engine: report definitions (validation, parameters and presets), the visual query
builder's compiler for four SQL dialects, the run engine (datasets in parallel, stats, comparison, sparklines, chart data,
text blocks), the server-side SVG renderer and the csv, json, html and svg exporters. The plugin entry, API, storage,
schedules and commands come on top of this. Contract: ``web-cli/docs/superpowers/specs/2026-12-19-reports-plugin-design.md``;
the output is pinned by the shared vectors ``2026-12-19-reports-vectors.json`` (the same file runs on the three servers)."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "📊"

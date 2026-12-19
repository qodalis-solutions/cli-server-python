# qodalis-cli-server-plugin-reports

Reports for Qodalis CLI servers: define a report once (where the data comes from, its parameters, how it is shown), view it
in the Console, download it as CSV, JSON, HTML or SVG and send it on a schedule. The same engine exists on the Node and
.NET servers (design: `web-cli/docs/superpowers/specs/2026-12-19-reports-plugin-design.md`; the shared vectors
`2026-12-19-reports-vectors.json` pin the output of all three).

```bash
pip install qodalis-cli-server-plugin-reports
```

This package holds the **engine** (the plugin entry, API, storage, schedules, commands and the Console page come on top of it):

```python
from qodalis_cli_reports import (
    validate_definition, resolve_params, compile_query, run_report, compute_chart_data,
    render_chart_svg, BUILTIN_EXPORTERS,
)
```

- `validate_definition(definition)`: shape, ids and references; raises `ReportError` (`invalid_definition` with a `path`).
- `resolve_params(definition, input, time_zone, now)`: types, defaults, presets (`last-7-days`, ...) and the text range `from..to`.
- `compile_query(model, dialect, schema, params)`: the visual query builder to SQL for postgres, mssql, mysql and sqlite.
- `await run_report(...)`: datasets in parallel (at most 4) through an injected `execute_dataset`, stats with comparison and
  sparklines, chart data and text blocks.
- `BUILTIN_EXPORTERS`: csv (formula-injection guard, zip for several datasets), json, html (self-contained, charts as inline
  SVG) and svg.

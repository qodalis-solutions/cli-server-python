# qodalis-cli-server-plugin-reports-xlsx

Excel (`xlsx`) export for the [reports plugin](../reports/README.md) of the Qodalis CLI server ([openpyxl](https://openpyxl.readthedocs.io)).

```bash
pip install qodalis-cli-server-plugin-reports qodalis-cli-server-plugin-reports-xlsx
```

The plugin is found by itself (entry point group `qodalis_cli.plugins`) or added in code, after the reports plugin (it
declares `requires: {"reports": "*"}`, order 71):

```python
from qodalis_cli_reports_xlsx import plugin as xlsx_entry
builder.add_plugin(reports_entry).add_plugin(xlsx_entry)   # reports first
```

It adds one exporter, `xlsx`, to the reports service (`context.services.get("reports").add_exporter(...)`). Download a
report as Excel from the Console, `GET /api/v1/qcli/reports/<id>/export?format=xlsx`, the terminal
(`reports export <id> --format xlsx`) or a schedule's delivery.

## The workbook

- **Summary** sheet first: title, description, run time (in the run's time zone), time zone, status, the parameters and the
  stats (value and change). Chart blocks are not drawn; a note lists them (use the HTML, PDF or PNG export for pictures).
- **One sheet per dataset**, in the definition's order, named after the dataset id (no `[]:*?/\`, at most 31 characters,
  unique). A bold, frozen header row (the column's label or key), an autofilter, column widths fitted to the first 1000 rows.
  Hidden columns are skipped. A dataset that failed is a sheet with its error.
- **Typed cells** with number formats:

| Column | Cell |
|---|---|
| `integer`, `number` | number, `#,##0` / `#,##0.00` by `decimals` |
| `currency` | number, `#,##0.00 "EUR"` (the column's `currency` or the row's `currencyColumn`) |
| `percent` | the report's value (25 = 25%), format `#,##0.0"%"` |
| `bytes` | number, `#,##0` |
| `duration` | a fraction of a day, `[h]:mm:ss` |
| `date`, `datetime` | an Excel date holding the wall-clock time of the run's time zone, `yyyy-mm-dd` / `yyyy-mm-dd hh:mm` |
| `boolean` | boolean |
| text | text; a string starting with `=` stays text (never a formula); an integer above 2^53 sent as text stays text |

A stat's `change` (a fraction) uses `0.0%`.

## Settings

None.

## Example

```python
data = await exporter.export(run, definition, {})   # bytes of the .xlsx
```

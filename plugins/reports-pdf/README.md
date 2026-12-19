# qodalis-cli-server-plugin-reports-pdf

PDF (`pdf`) and PNG (`png`) export for the [reports plugin](../reports/README.md) of the Qodalis CLI server, through headless
Chromium ([Playwright](https://playwright.dev/python)).

```bash
pip install qodalis-cli-server-plugin-reports qodalis-cli-server-plugin-reports-pdf
playwright install chromium
```

The plugin is found by itself (entry point group `qodalis_cli.plugins`) or added in code, after the reports plugin (it
declares `requires: {"reports": "*"}`, order 71):

```python
from qodalis_cli_reports_pdf import plugin as pdf_entry
builder.add_plugin(reports_entry).add_plugin(pdf_entry)   # reports first
```

It adds two exporters to the reports service (`context.services.get("reports").add_exporter(...)`):

- **`pdf`**: the reports plugin's HTML export printed by Chromium: page size and orientation, backgrounds, a header with the
  report title, a footer with the run time and `Page x of y`. `pageSize=` and `landscape=` on a download override the settings.
- **`png`**: one chart block (`block=`; optional when the report has one chart), the chart's SVG screenshotted at 2x
  (an 800 x 420 chart is a 1600 x 840 image).

```bash
curl -o sales.pdf "http://localhost:8048/api/v1/qcli/reports/sales/export?format=pdf&pageSize=Letter&landscape=true"
curl -o trend.png "http://localhost:8048/api/v1/qcli/reports/sales/export?format=png&block=trend"
```

## Settings

| Key | Default | Meaning |
|---|---|---|
| `chromiumPath` | `""` | The Chromium or Chrome executable; empty: Playwright's managed Chromium |
| `pageSize` | `A4` | `A4`, `Letter`, `A3` or `Legal` |
| `landscape` | `false` | Landscape instead of portrait |
| `maxConcurrent` | `2` | Pages rendered at once (1-8); other exports wait for a free slot |

Settings are read on every export (a changed `chromiumPath` starts a new browser with the next one).

## Installing Chromium

The package does **not** download a browser. Install one of:

```bash
# Playwright's managed Chromium (the cache of the user that runs the server)
playwright install chromium
# Docker / a slim Linux image: also the system libraries Chromium needs
playwright install --with-deps chromium
# or the distribution's package, then set the chromiumPath setting to its executable
apt-get install -y chromium        # /usr/bin/chromium
```

Without a browser (or with a wrong `chromiumPath`) an export answers `400` with code `format_unavailable` and a message that
says how to install one; the rest of the server is not affected.

## How it runs

One browser per process, launched with the first export and reused (launched again if it dies), closed on server shutdown
(`context.restart.on_shutdown`). Each export opens a page in a fresh context with **JavaScript disabled and every network
request blocked** (the report HTML is self-contained), prints or screenshots it, and closes it. At most `maxConcurrent` pages
are open at once.

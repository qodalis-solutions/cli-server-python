# qodalis-cli-server-plugin-weather

Weather information commands plugin for [Qodalis CLI Server (Python)](https://github.com/qodalis-solutions/cli-server-python). Provides current conditions and 3-day forecast lookups using the wttr.in API.

## Install

```bash
pip install qodalis-cli-server-plugin-weather
```

## Quick Start

```python
from qodalis_cli import create_cli_server
from qodalis_cli_weather import WeatherModule

def configure(builder):
    builder.add_module(WeatherModule())

app = create_cli_server(configure=configure)
```

## Commands

| Command | Description |
|---|---|
| `weather [location]` | Show current weather conditions (defaults to London) |
| `weather current [location]` | Show current weather conditions |
| `weather forecast [location]` | Show a 3-day weather forecast |

## Parameters

| Parameter | Alias | Default | Description |
|---|---|---|---|
| `--location` | `-l` | `London` | City name to get weather for |

The location can also be passed as the command value (e.g., `weather Paris`).

## Example Output

The web terminal shows a spinner while the server fetches, then a heading and a key-value (current) or a table
(forecast) with number columns. As plain text (MCP, older clients):

```
Fetching the weather for Paris
Weather for Paris, France
Condition: Partly cloudy
Temperature (°C): 18
Feels like (°C): 17
Humidity (%): 65
Wind (km/h): 15
Wind direction: SW
Visibility (km): 10
Pressure (hPa): 1015
```

`weather forecast Paris` prints a table Date, Condition, Min (°C), Max (°C), Rain (%). A failed fetch is an error
(`Error: failed to fetch weather data: <message>`), exit code 1.

## Terminal commands

The commands are listed under [Commands](#commands); they need no permission beyond `commands:execute` on a protected
server.

## Install from the Console

Installable at runtime from the server plugin store (the Console's Plugins → Store, or
`admin plugins install weather`; it loads at the next start), or in code through the same entry, its options the
defaults of the settings below (a saved setting overrides them):

```python
from qodalis_cli_weather import plugin as weather

builder.add_plugin(weather, {...})
```

Entry point `weather = "qodalis_cli_weather.plugin:create_plugin"` (group `qodalis_cli.plugins`), load order 50. Its settings
(provider `weather`, section `settings`; `config set weather.settings.<key> <value>`, then a restart):

| Setting | Type | Default | |
|---|---|---|---|
| `defaultLocation` | string | `"London"` | The place when a command names none |

## License

MIT

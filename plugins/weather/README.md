# qodalis-cli-server-plugin-weather

Weather plugin for [Qodalis server for Python](https://github.com/qodalis-solutions/cli-server-python): current
conditions and a 3-day forecast from [Open-Meteo](https://open-meteo.com) (no key needed), as terminal commands, a REST API and a page of the Qodalis Console.

## Install

```bash
pip install qodalis-cli-server-plugin-weather
```

## Quick Start

```python
from qodalis_cli import create_cli_server
from qodalis_cli_weather import CliWeatherBuilder

result = create_cli_server()
# The commands, the API (/api/v1/qcli/weather) and the Console's Weather page (/qcli/modules/weather)
result.mount_plugin(CliWeatherBuilder().set_default_location("Paris").build())
```

Only the commands: `builder.add_module(WeatherModule())` in `configure`.

`CliWeatherBuilder`: `set_default_location(place or function)` (read on every command and request),
`set_fetch(fetch)` (how Open-Meteo's JSON is fetched for a URL, e.g. a fake in tests), `set_cache(WeatherCache(...))`,
`set_console_dir(path | False)`.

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

## REST API

Mounted at `/api/v1/qcli/weather`. On a protected server (users plugin) the routes need a signed-in caller and no
specific permission, like the commands.

`GET /api/v1/qcli/weather/current?location=<place>`: `location` is optional (missing or blank: the
`defaultLocation` setting).

```json
{ "query": "paris", "location": "Paris, France", "condition": "Partly cloudy", "temperatureC": 12,
  "feelsLikeC": 10, "humidity": 71, "windKmh": 14, "windDirection": "WSW", "visibilityKm": 10,
  "pressureHpa": 1016, "observedAt": "2026-12-03T10:15:00Z" }
```

`query` is the place asked for (the default applied, trimmed), `location` the place Open-Meteo's geocoder found
(`<name>, <country>`; a `<lat>,<lon>` place is not geocoded and is named as asked). Numbers and texts are `null` when
Open-Meteo sent no usable value; temperatures, humidity, wind and pressure are whole numbers (rounded half away from
zero). `observedAt` is Open-Meteo's observation time (`current.time`, local) converted to UTC with
`utc_offset_seconds`, whole seconds; `null` when it cannot be parsed. A place can be a name (`Paris`), a name with a
country, region or country code (`Paris, France`: the first result matching it is used) or coordinates
(`51.5,-0.12`).

`GET /api/v1/qcli/weather/forecast?location=<place>&days=<1-3>`: `days` is optional (missing: 3; blank, not 1 to 3 in
digits, or repeated: 400).

```json
{ "query": "paris", "location": "Paris, France",
  "days": [ { "date": "2026-12-03", "condition": "Light rain", "minC": 6, "maxC": 11, "rain": 80 } ] }
```

The values of `weather forecast` per day: the condition is the WMO weather code of the day as text; `rain` is the day's
highest chance of rain (%).

| Status | Body |
|---|---|
| 400 | `{ "error": "location is too long (100 characters at most)" }` |
| 400 | `{ "error": "days must be a number from 1 to 3" }` |
| 404 | `{ "error": "place not found: <place>" }` (the geocoder knows no such place) |
| 502 | `{ "error": "failed to fetch weather data: <message>" }` (Open-Meteo failed or answered something unusable) |

Answers are cached in memory per place (lower-cased, trimmed) for 10 minutes, at most 100 places (the oldest dropped);
one Open-Meteo lookup serves both routes, and requests for a place being fetched wait for that lookup. Failures are not
cached. The commands always fetch live. The commands and the routes share one mapping
(`map_current_weather`, `map_weather_forecast`).

## Console page

The Qodalis Console's Weather page (`@qodalis/console-module-weather`), served at `/qcli/modules/weather` with a
card on the Overview: a place field (empty: the default place), the current conditions, the 3-day forecast, recent
places and a link to the `defaultLocation` setting. Registered as id `weather`, group `data`, order 30, no
permission, widgets `overview`.

The wheel embeds the module's build in `qodalis_cli_weather/console/` (`scripts/copy_console.py`: a sibling
`qodalis-console/modules/weather/dist`, else the npm package `@qodalis/console-module-weather` in a `node_modules`
above). Without a build the page is left out (a warning is logged); `set_console_dir(path)` serves another build.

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
| `defaultLocation` | string | `"London"` | The place when a command or the Weather page names none (read live) |

## License

MIT

## Attribution

Weather data by Open-Meteo.com (CC BY 4.0)

## Health

Open-Meteo is listed in the server's health list at start as `weather` (name `Weather`): `unknown` until the first call, `ok` after an answer, `failing` when a call fails or Open-Meteo answers 5xx (an unknown place is not a failure).

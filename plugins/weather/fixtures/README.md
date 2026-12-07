# Weather fixtures

Shared by the Node, Python and .NET servers (the Python and .NET ports copy this folder).

- `api/`: Open-Meteo answers in the shape the real APIs send. `geocoding-london.json`, `geocoding-paris.json` (Paris,
  Texas is listed before Paris, France, to prove the qualifier match), `forecast-london.json`, `forecast-paris.json` and
  `forecast-coordinates.json` were recorded from the live APIs on 2026-12-07 (shortened); `geocoding-not-found.json` is
  the answer for an unknown place (no `results`); `geocoding-missing.json` and `forecast-missing.json` are hand-made (as are `forecast-integer-coordinates.json`, integer coordinates `10, 20`, and
  `forecast-midpoints.json`, every rounding midpoint):
  an unknown weather code, strings and nulls where numbers belong, missing keys, short arrays, a negative offset,
  half values that round away from zero, and a place without a country.
- `scenarios.json`: per scenario the place as asked and the fixture the geocoding request and the forecast request
  answer (`null`: that request is not made).
- `expected/`: what the plugin must produce. `requests.json` (the URLs requested per scenario), `rest/<scenario>.current.json`
  and `<scenario>.forecast.json` (`{ request, status, body }`; compared as parsed JSON) and `commands.v2.jsonl`,
  `commands.v1.jsonl` (one line per command: `{ command, exitCode, outputs }`; byte for byte).
  The place is passed to the REST routes as `?location=<place>`, to the commands as one quoted argument
  (`weather current "Paris, France"`).

Regenerate the expected files with `npm run generate:weather-expected` after a deliberate change; the test
`weather-expected.test.ts` fails when a committed file differs from what the code produces.

## Rules for ports

- Numbers in URLs are written like JS `String(number)`: `latitude=10`, not `10.0`; `-12.5`, not `-12.50`.
- All rounding is half away from zero, not banker's: 2.5 -> 3, -2.5 -> -3, 24.15 km -> 24.2; a result of -0 is 0.
- Compass index = `floor(deg / 22.5 + 0.5)` mod 16, with a proper modulo (never negative): 11.25 -> NNE, 359 -> N.
- `hiddenPages` duplicates are kept as stored and removed when read: `GET /config` returns what was stored.
- Ids with a trailing newline (or any `\n`, `\r`) must be rejected.

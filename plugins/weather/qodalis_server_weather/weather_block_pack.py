"""The block pack of the weather plugin: the block ``weather:forecast`` for the site plugin (``site.blocks``), the example of a block that a plugin adds (the Node plugin's
``weather-block-pack.ts``, byte for byte).  The template is a container with the city and the units as data attributes; the script (the plugin's own code, trusted,
no sandbox unless the page has an uploaded theme's script) reads the public route and fills the block with text; nothing it receives is ever put in as HTML."""

from __future__ import annotations

from typing import Any

from .weather_public import WEATHER_PUBLIC_PREFIX

#: The pack's id and the id of the plugin that registers it.
WEATHER_PACK_ID = "weather"

_SCRIPT = r"""(function () {
    'use strict';
    var ROUTE = '__ROUTE__';
    function el(tag, className, value) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (value !== undefined) node.textContent = value;
        return node;
    }
    function cell(tag, className, value) {
        return el(tag, className, value);
    }
    function lang() {
        return document.documentElement && document.documentElement.lang ? document.documentElement.lang : undefined;
    }
    function dayLabel(date, first) {
        var l = lang();
        try {
            if (first) {
                var today = new Intl.RelativeTimeFormat(l, { numeric: 'auto' }).format(0, 'day');
                return today.charAt(0).toUpperCase() + today.slice(1);
            }
            var parts = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(date));
            if (!parts) return String(date);
            return new Intl.DateTimeFormat(l, { weekday: 'short', day: 'numeric' }).format(new Date(Number(parts[1]), Number(parts[2]) - 1, Number(parts[3]), 12));
        } catch (e) {
            return String(date);
        }
    }
    function failed(box) {
        box.className = box.className.replace(' is-loading', '');
        box.setAttribute('aria-busy', 'false');
        box.textContent = '';
        box.appendChild(el('p', 'weather-forecast__status', 'The forecast is not available right now.'));
    }
    function fill(box) {
        box.className = box.className + ' is-loading';
        box.setAttribute('aria-busy', 'true');
        var units = box.getAttribute('data-units') === 'imperial' ? 'imperial' : 'metric';
        var unit = units === 'imperial' ? '\u00b0F' : '\u00b0C';
        var url = ROUTE + '?city=' + encodeURIComponent(box.getAttribute('data-city') || '') + '&units=' + units;
        fetch(url, { credentials: 'omit' })
            .then(function (res) { if (!res.ok) throw new Error('status ' + res.status); return res.json(); })
            .then(function (data) {
                var table = el('table', 'weather-forecast__table');
                table.appendChild(el('caption', 'weather-forecast__place', String(data.location || '')));
                var body = el('tbody');
                (data.days || []).forEach(function (day, i) {
                    var row = el('tr', 'weather-forecast__day');
                    var th = cell('th', 'weather-forecast__date', dayLabel(day.date, i === 0));
                    th.setAttribute('scope', 'row');
                    row.appendChild(th);
                    row.appendChild(cell('td', 'weather-forecast__condition', day.condition == null ? '' : String(day.condition)));
                    row.appendChild(cell('td', 'weather-forecast__temps', (day.min == null ? '?' : day.min) + ' / ' + (day.max == null ? '?' : day.max) + unit));
                    var rain = cell('td', 'weather-forecast__rain');
                    if (day.rain != null) {
                        rain.appendChild(el('span', 'weather-forecast__amount', day.rain + '%'));
                        rain.appendChild(el('span', 'weather-forecast__sr', ' rain'));
                    }
                    row.appendChild(rain);
                    body.appendChild(row);
                });
                table.appendChild(body);
                box.textContent = '';
                box.appendChild(table);
                box.className = box.className.replace(' is-loading', '');
                box.setAttribute('aria-busy', 'false');
            })
            .catch(function () { failed(box); });
    }
    var boxes = document.querySelectorAll('.weather-forecast');
    for (var i = 0; i < boxes.length; i++) fill(boxes[i]);
})();
"""

_TEMPLATE = r"""<div class="weather-forecast" data-city="{{city}}" data-units="{{units}}" aria-live="polite"><p class="weather-forecast__status">Forecast for {{city}}</p><div class="weather-forecast__skeleton" aria-hidden="true"><span></span><span></span><span></span></div></div>"""

_CSS = r""".weather-forecast{padding:1rem;border:1px solid rgba(127,127,127,.35);border-radius:.5rem}
.weather-forecast__table{width:100%;border-collapse:collapse}
.weather-forecast__place{text-align:left;font-weight:600;padding-bottom:.5rem}
.weather-forecast__table th,.weather-forecast__table td{text-align:left;padding:.25rem .5rem .25rem 0;font-weight:400}
.weather-forecast__date{font-weight:600}
.weather-forecast__rain{white-space:nowrap}
.weather-forecast__amount::before{content:"";display:inline-block;width:.45em;height:.65em;margin-right:.3em;border-radius:50% 50% 50% 50%/65% 65% 35% 35%;background:currentColor;opacity:.6;transform:rotate(0deg)}
.weather-forecast__sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.weather-forecast__status{margin:0;opacity:.7}
.weather-forecast__skeleton{display:none;gap:.5rem;margin-top:.75rem}
.weather-forecast.is-loading .weather-forecast__skeleton{display:grid}
.weather-forecast__skeleton span{display:block;height:1rem;border-radius:.25rem;background:rgba(127,127,127,.25);animation:weather-forecast-pulse 1.2s ease-in-out infinite}
@keyframes weather-forecast-pulse{50%{opacity:.4}}
@media (prefers-reduced-motion:reduce){.weather-forecast__skeleton span{animation:none}}"""


def weather_block_pack() -> dict[str, Any]:
    """The pack as ``site.blocks.register`` takes it."""
    return {
        "id": WEATHER_PACK_ID,
        "name": "Weather",
        "blocks": [
            {
                "type": "weather:forecast",
                "name": "Weather forecast",
                "category": "content",
                "description": "The forecast of the next days for a city (the weather plugin)",
                "template": "blocks/forecast.html",
                "fields": [
                    {"name": "city", "label": "City", "type": "string", "maxLength": 100, "default": "London"},
                    {"name": "units", "label": "Units", "type": "select", "options": [{"value": "metric", "label": "Metric (\u00b0C)"}, {"value": "imperial", "label": "Imperial (\u00b0F)"}], "default": "metric"},
                ],
            },
        ],
        "css": ["css/weather.css"],
        "js": ["js/weather.js"],
        "files": [
            {"path": "blocks/forecast.html", "content": _TEMPLATE},
            {"path": "css/weather.css", "content": _CSS},
            {"path": "js/weather.js", "content": _SCRIPT.replace("__ROUTE__", WEATHER_PUBLIC_PREFIX + "/forecast")},
        ],
        "publicRoutes": [WEATHER_PUBLIC_PREFIX + "/"],
    }

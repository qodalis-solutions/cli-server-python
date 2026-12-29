"""The reports plugin carries a copy of the messaging template renderer; both must render the same."""

from pathlib import Path

import pytest

import qodalis_server_messaging.template as original
import qodalis_server_reports.template as copy

DATA = {
    "params": {"range": {"from": "2026-12-01T00:00:00Z"}, "n": 1234.5678},
    "run": {"startedAt": "2026-12-19T10:30:00Z"},
    "items": [{"name": "a"}, {"name": "<b>"}],
    "empty": [],
    "flag": True,
}
TEMPLATES = [
    "Hello {{ params.n | number:2 }}",
    "{{ run.startedAt | date:'yyyy-MM-dd HH:mm' }}",
    "{{#each items}}- {{ this.name }}\n{{/each}}",
    "{{#if flag}}yes{{else}}no{{/if}} {{#if empty}}x{{else}}empty{{/if}}",
    "{{{ params.n }}} {{ missing.path }} {{ params.range.from | upper }}",
]


@pytest.mark.parametrize("template", TEMPLATES)
def test_same_output(template):
    assert copy.render_template(template, DATA) == original.render_template(template, DATA)
    assert copy.render_template(template, DATA, html=True) == original.render_template(template, DATA, html=True)


@pytest.mark.parametrize("bad", ["{{ x", "{{#if a}}", "{{ a | nope }}", "{{/if}}"])
def test_same_syntax_errors(bad):
    with pytest.raises(copy.TemplateSyntaxError):
        copy.compile_template(bad)
    with pytest.raises(original.TemplateSyntaxError):
        original.compile_template(bad)


def test_the_file_is_a_copy():
    def body(module) -> str:
        text = Path(module.__file__).read_text("utf-8")
        start = text.index("MAX_DEPTH = 20")
        end = text.index("def check_template") if "def check_template" in text else len(text)
        return text[start:end].rstrip() + "\n"

    assert body(copy) == body(original)


@pytest.mark.parametrize("zone", [None, "UTC", "Europe/Chisinau", "America/New_York", "Not/AZone"])
def test_same_output_in_a_time_zone(zone):
    t = "{{ run.startedAt | date:'yyyy-MM-dd HH:mm' }}"
    assert copy.render_template(t, DATA, False, zone) == original.render_template(t, DATA, False, zone)
    assert copy.render_template(t, DATA, False, "Europe/Chisinau") == "2026-12-19 12:30"

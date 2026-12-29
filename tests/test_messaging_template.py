"""The messaging template renderer against the shared vectors (every server runs the same file) and extra cases."""

import json
from pathlib import Path

import pytest

from qodalis_server_messaging.model import MessagingError
from qodalis_server_messaging.template import (
    TemplateLimitError,
    TemplateSyntaxError,
    check_template,
    compile_template,
    line_column,
    render_compiled,
    render_template,
)

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "messaging" / "template-vectors.json").read_text("utf-8"))["cases"]


def test_has_the_vectors():
    assert len(VECTORS) >= 30


@pytest.mark.parametrize("vector", VECTORS, ids=[v["name"] for v in VECTORS])
def test_vector(vector):
    html = vector["mode"] == "html"
    if vector.get("error"):
        with pytest.raises(TemplateSyntaxError) as err:
            render_template(vector["template"], vector["data"], html, vector.get("timeZone"))
        assert err.value.position == vector["position"]
    else:
        assert render_template(vector["template"], vector["data"], html, vector.get("timeZone")) == vector["expected"]


def test_compiles_once_and_renders_many_times():
    c = compile_template("{{ a }}-{{ __class__ }}-{{ __dict__ }}")
    assert render_compiled(c, {"a": 1}, False) == "1--"
    assert render_compiled(c, {"a": 2}, False) == "2--"


def test_objects_render_as_json():
    assert render_template("{{ o }}", {"o": {"x": 1}}, False) == '{"x":1}'
    assert render_template("{{ l }}", {"l": [1, "é"]}, False) == '[1,"é"]'


def test_only_own_keys_are_read():
    class Obj:
        attr = "no"

    assert render_template("{{ a.__class__ }}{{ a.keys }}{{ a.attr }}{{ __class__ }}", {"a": {}}, False) == ""
    assert render_template("{{ o.attr }}{{ o.__class__ }}", {"o": Obj()}, False) == ""
    assert render_template("{{#each xs}}{{ this.__class__ }}{{ this.upper }}{{ __class__ }}{{/each}}", {"xs": ["a"]}, False) == ""


def test_quoted_filter_arguments_may_hold_colon_or_pipe():
    assert render_template("{{ d | date:'HH:mm | yyyy' }}", {"d": "2026-12-14T21:05:00Z"}, False) == "21:05 | 2026"


def test_non_matching_input_is_rendered_as_given():
    assert render_template("{{ v | number:2 }}|{{ w | date:'yyyy' }}", {"v": "abc", "w": "nope"}, False) == "abc|nope"
    assert render_template("{{ v | number:1 }}", {"v": "2.25"}, False) == "2.3"
    assert render_template("{{ v | number:2 }}", {"v": -2.675}, False) == "-2.68"
    assert render_template("{{ v | number:0 }}", {"v": -0.4}, False) == "0"


def test_html_escapes_filters_but_not_triple():
    assert render_template("{{ v | upper }}{{{ v | lower }}}", {"v": "<A>"}, True) == "&lt;A&gt;<a>"


def test_outer_data_and_item_priority():
    t = "{{#each xs}}{{ name }}{{/each}}"
    assert render_template(t, {"name": "outer", "xs": [{"name": "in"}, {}]}, False) == "inouter"


def test_nesting():
    t = "{{#each a}}{{#each this.b}}{{ this }}{{/each}};{{/each}}"
    assert render_template(t, {"a": [{"b": [1, 2]}, {"b": [3]}]}, False) == "12;3;"


def test_syntax_errors():
    for src in ("{{ else }}", "{{#if a}}{{else}}{{else}}{{/if}}", "{{ a b }}", "{{ a | number }}", "{{ a | number:x }}",
                "{{ a | upper:1 }}", "{{ a | date }}", "{{#if}}x{{/if}}", "{{#each xs}}x{{/if}}"):
        with pytest.raises(TemplateSyntaxError):
            compile_template(src)
    with pytest.raises(TemplateSyntaxError, match="at 2"):
        compile_template("ab{{#each x}}{{ y }}")


def test_nesting_depth_limit():
    ok = "{{#if a}}" * 20 + "x" + "{{/if}}" * 20
    compile_template(ok)
    with pytest.raises(TemplateSyntaxError):
        compile_template("{{#if a}}" * 21 + "{{/if}}" * 21)


def test_runaway_limits():
    with pytest.raises(TemplateLimitError):
        render_template("{{#each xs}}{{#each xs}}x{{/each}}{{/each}}", {"xs": list(range(200))}, False)
    with pytest.raises(TemplateLimitError):
        render_template("{{#each xs}}{{ big }}{{/each}}", {"xs": [1] * 20, "big": "y" * 100_000}, False)


def test_line_column():
    assert line_column("abc", 0) == (1, 1)
    assert line_column("ab\ncd{{", 5) == (2, 3)


def test_check_template():
    check_template("Hi {{ name }}", "body")
    with pytest.raises(MessagingError) as err:
        check_template("line1\nab {{#if x}}\n{{/each}}", "subject")
    e = err.value
    assert (e.status, e.field, e.position, e.line, e.column) == (400, "subject", 19, 3, 1)
    assert e.body()["position"] == 19

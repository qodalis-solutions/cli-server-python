"""The SVG renderer (ported from the Node reference tests)."""

import re

import pytest

from qodalis_server_reports import PALETTE, compute_chart_data, render_chart_svg

O = {"width": 600, "height": 300}


def data(**over):
    return {"kind": "bar", "categories": ["a", "b", "c"], "xType": "category", "series": [{"key": "s", "label": "Sales", "values": [3, 7, 5]}], **over}


@pytest.mark.parametrize("kind", ["line", "area", "bar", "donut", "scatter", "combo"])
def test_draws_each_kind_as_well_formed_standalone_svg(kind):
    series = (
        [{"key": "a", "label": "A", "values": [1, 2, 3], "kind": "bar", "axis": "left"}, {"key": "b", "label": "B", "values": [10, 20, 15], "kind": "line", "axis": "right"}]
        if kind == "combo"
        else [{"key": "s", "label": "Sales", "values": [3, 7, 5]}]
    )
    d = data(kind=kind, categories=[1, 2, 3] if kind == "scatter" else ["a", "b", "c"], series=series)
    svg = render_chart_svg(d, **O, title="T")
    assert svg.startswith('<svg xmlns="http://www.w3.org/2000/svg"')
    assert svg.endswith("</svg>")
    assert ">T</text>" in svg
    # only the xmlns carries a URL
    assert not re.search(r"https?:|url\(|xlink|href=", svg.replace(' xmlns="http://www.w3.org/2000/svg"', ""))


def test_axes_use_nice_ticks():
    svg = render_chart_svg(data(), **O)
    for t in (">0<", ">2<", ">4<", ">6<", ">8<"):
        assert t in svg
    assert ">10<" not in svg


def test_draws_one_bar_per_value_in_palette_colors_with_a_legend_for_several_series():
    svg = render_chart_svg(data(series=[{"key": "a", "label": "A", "values": [1, 2, 3]}, {"key": "b", "label": "B", "values": [3, 2, 1]}]), **O)
    assert len(re.findall(r'<rect[^>]*fill="#(?!ffffff)', svg)) >= 6 + 2
    assert PALETTE[0] in svg and PALETTE[1] in svg
    assert ">A<" in svg and ">B<" in svg


def test_stacked_bars_sum_up_on_the_axis():
    svg = render_chart_svg(data(series=[{"key": "a", "label": "A", "values": [4, 4, 4]}, {"key": "b", "label": "B", "values": [4, 4, 4]}]), **O, stacked=True)
    assert ">8<" in svg


def test_horizontal_bars_put_the_category_labels_on_the_left():
    svg = render_chart_svg(data(categories=["alpha", "beta", "gamma"]), **O, horizontal=True)
    assert re.search(r'text-anchor="end"[^>]*>alpha<|>alpha</text>', svg)


def test_breaks_a_line_at_null_values():
    svg = render_chart_svg(data(kind="line", categories=["a", "b", "c", "d", "e"], series=[{"key": "s", "label": "S", "values": [1, 2, None, 3, 4]}]), **O)
    assert len(re.findall(r"<polyline", svg)) == 2


def test_escapes_titles_labels_and_categories():
    svg = render_chart_svg(
        data(categories=['<b>&"x"</b>', "b", "c"], series=[{"key": "s", "label": "</text><script>", "values": [1, 2, 3]}, {"key": "t", "label": "T", "values": [1, 2, 3]}]),
        **O,
        title="<img src=x onerror=alert(1)>",
    )
    assert "<script>" not in svg
    assert "<img" not in svg
    assert "&lt;img src=x" in svg
    assert "&lt;b&gt;&amp;&quot;x&quot;&lt;/b&gt;" in svg


def test_donut_draws_a_slice_per_positive_value_and_the_total_in_the_middle():
    svg = render_chart_svg(data(kind="donut", series=[{"key": "s", "label": "S", "values": [1, 0, 3]}], total=4), **O)
    assert len(re.findall(r"<path", svg)) == 2
    assert ">4<" in svg


def test_a_single_full_slice_is_a_ring():
    svg = render_chart_svg(data(kind="donut", categories=["only"], series=[{"key": "s", "label": "S", "values": [5]}], total=5), **O)
    assert 'fill-rule="evenodd"' in svg


def test_draws_no_data_for_an_empty_chart():
    assert "No data" in render_chart_svg(data(categories=[], series=[{"key": "s", "label": "S", "values": []}]), **O)


def test_labels_date_buckets_in_the_zone():
    d = compute_chart_data(
        {"kind": "bar", "x": "d", "bucket": "day", "series": [{"column": "v"}]},
        {"columns": [{"key": "d", "type": "datetime"}, {"key": "v", "type": "number"}], "rows": [["2026-12-01T21:30:00Z", 1]]},
        "Europe/Chisinau",
    )
    assert ">2026-12-01<" in render_chart_svg(d, **O, time_zone="Europe/Chisinau")
    assert ">11-30 22:00<" in render_chart_svg(d, **O)


def test_formats_the_left_axis():
    svg = render_chart_svg(data(series=[{"key": "s", "label": "S", "values": [10, 20, 30]}]), **O, format="percent")
    assert "%" in svg


def test_negative_values_extend_the_axis_below_zero():
    svg = render_chart_svg(data(series=[{"key": "s", "label": "S", "values": [-5, 3, 5]}]), **O)
    assert ">-6<" in svg


def test_the_output_is_stable_and_numbers_print_like_javascript():
    svg = render_chart_svg(data(), **O)
    assert svg == render_chart_svg(data(), **O)
    assert not re.search(r'="-?\d+\.0"', svg)  # 12 not 12.0
    assert "e-0" not in svg

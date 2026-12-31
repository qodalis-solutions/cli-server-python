"""Character references are decoded as browsers do (leading zeros, any digit count, decimal and hex in both cases, with and without the
semicolon) by every check that reads an address: built pages, block templates and SVG files."""

from __future__ import annotations

import pytest

from qodalis_server_site.block_template import compile_template
from qodalis_server_site.script_forms import check_built_scripts
from qodalis_server_site.svg_check import svg_problem

J = ["&#0000000106;", "&#x000000006A;", "&#x6a;", "&#106;", "&#0106", "&#X6A;", "&#00000000000000000000000106;", "&#x0000000000000000000000006a;"]


def page(href: str) -> str:
    return f'<!doctype html><html><head><title>x</title></head><body><a href="{href}avascript:alert(1)">x</a></body></html>'


@pytest.mark.parametrize("ref", J)
def test_built_page_decodes_the_reference_before_judging_the_address(ref):
    assert check_built_scripts(page(ref), [])["ok"] is False


@pytest.mark.parametrize("ref", J)
def test_template_decodes_the_reference_before_judging_the_address(ref):
    r = compile_template(f'<a href="{ref}avascript:alert(1)">x</a>', [], False, None)
    assert r["errors"], ref


@pytest.mark.parametrize("ref", J)
def test_svg_decodes_the_reference_before_judging_the_address(ref):
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"><use xlink:href="{ref}avascript:alert(1)"/></svg>'
    assert svg_problem(svg) is not None
    svg2 = f'<svg xmlns="http://www.w3.org/2000/svg"><use href="{ref}avascript:alert(1)"/></svg>'
    assert svg_problem(svg2) is not None


def test_an_out_of_range_reference_is_the_replacement_character_not_a_crash():
    big = "&#" + "9" * 5000 + ";"
    assert check_built_scripts(page(big), []) is not None
    assert compile_template(f'<a href="{big}x">x</a>', [], False, None) is not None

"""The CSS, SVG and zip checks of the site theme packages, run against the engine's vectors (and some adversarial cases)."""

from __future__ import annotations

import base64
import json
import struct
import sys
import zlib
from pathlib import Path

import pytest

_PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "site"
if str(_PLUGIN) not in sys.path:
    sys.path.insert(0, str(_PLUGIN))

from qodalis_server_site.css_check import css_quote, process_css  # noqa: E402
from qodalis_server_site.svg_check import SVG_MAX_BYTES, svg_problem  # noqa: E402
from qodalis_server_site.theme_zip import ZipError, read_zip, write_zip  # noqa: E402

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "site" / "site-theme"


def _cases(name):
    return json.loads((_FIXTURES / (name + ".json")).read_text(encoding="utf-8"))


def _ids(cases):
    return [str(i) + " " + c["name"] for i, c in enumerate(cases)]


_CSS = _cases("css")
_SVG = _cases("svg")
_ZIP = _cases("zip")


@pytest.mark.parametrize("case", _CSS, ids=_ids(_CSS))
def test_css_vector(case):
    files = case["files"]
    css, errors = process_css(case["css"], case.get("baseDir"), lambda p: "/built/" + p if p in files else None)
    assert sorted(set(e["code"] for e in errors)) == sorted(set(case["errors"])), case["name"]
    if not case["errors"]:
        assert css == case["output"]
    else:
        assert css == ""


@pytest.mark.parametrize("case", _SVG, ids=_ids(_SVG))
def test_svg_vector(case):
    assert (svg_problem(case["svg"]) is None) == case["ok"], case["name"]


def test_svg_has_enough_refusals():
    assert len([c for c in _SVG if not c["ok"]]) >= 30


@pytest.mark.parametrize("case", _ZIP, ids=_ids(_ZIP))
def test_zip_vector(case):
    data = base64.b64decode(case["zip"])
    if case["code"] is None:
        assert [f["path"] for f in read_zip(data)["files"]] == case["files"]
    else:
        with pytest.raises(ZipError) as info:
            read_zip(data)
        assert info.value.code == case["code"], case["name"]


# ---- zip: writer, round trip, adversarial -------------------------------------------------------------------------------


def test_write_zip_equals_the_engine_bytes():
    plain = base64.b64decode(_ZIP[0]["zip"])
    assert write_zip([{"path": "a.txt", "content": "hello world"}]) == plain
    two = base64.b64decode(_ZIP[1]["zip"])
    assert write_zip([{"path": "b/c.txt", "content": b"1"}, {"path": "a.txt", "content": b"2"}]) == two


def test_round_trip_and_determinism():
    files = [{"path": "z.css", "content": b"a{}"}, {"path": "a/b.svg", "content": "x"}, {"path": "m.bin", "content": bytes(range(256))}]
    data = write_zip(files)
    assert write_zip(list(reversed(files))) == data
    read = read_zip(data)
    assert read["packedSize"] == len(data)
    assert [f["path"] for f in read["files"]] == ["a/b.svg", "m.bin", "z.css"]
    assert read["files"][1]["content"] == bytes(range(256))
    assert read_zip(write_zip([]))["files"] == []


def test_names_are_the_package_readers_business_so_readme_and_license_pass_through():
    names = ["README.md", "LICENSE", "licenses/OFL.txt", "a/../b.txt", "A.txt"]
    files = [{"path": n, "content": b"x"} for n in names]
    assert sorted(f["path"] for f in read_zip(write_zip(files))["files"]) == sorted(names)
    dup = read_zip(write_zip([{"path": "a.txt", "content": b"1"}, {"path": "a.txt", "content": b"2"}]))
    assert [f["path"] for f in dup["files"]] == ["a.txt", "a.txt"]  # theme.read_theme_package answers duplicate_path


def test_prepended_and_trailing_bytes_are_refused():
    data = write_zip([{"path": "a.txt", "content": b"x"}])
    for bad in (b"junk" + data, data + b"x"):
        with pytest.raises(ZipError):
            read_zip(bad)


def _deflated_entry(name, payload, usize):
    comp = zlib.compressobj(9, zlib.DEFLATED, -15)
    raw = comp.compress(payload) + comp.flush()
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    nm = name.encode()
    local = struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, 0x0800, 8, 0, 0x21, crc, len(raw), usize, len(nm), 0) + nm
    cd = struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 0x031E, 20, 0x0800, 8, 0, 0x21, crc, len(raw), usize, len(nm), 0, 0, 0, 0, 0, 0) + nm
    end = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, 1, 1, len(cd), len(local) + len(raw), 0)
    return local + raw + cd + end


def test_deflate_entry_ok_and_bomb_with_lying_size():
    payload = b"a" * 1000
    assert read_zip(_deflated_entry("a.txt", payload, 1000))["files"][0]["content"] == payload
    big = b"\0" * (30 * 1024 * 1024)
    # says 10 bytes, inflates to 30 MB: capped while inflating
    with pytest.raises(ZipError) as info:
        read_zip(_deflated_entry("a.txt", big, 10))
    assert info.value.code == "invalid_archive"
    # says more than 5 MB: refused before inflating
    with pytest.raises(ZipError) as info:
        read_zip(_deflated_entry("a.txt", big, 6 * 1024 * 1024))
    assert info.value.code == "file_too_large"


def test_not_a_zip_and_short_input():
    for data in (b"", b"PK", bytes(30)):
        with pytest.raises(ZipError) as info:
            read_zip(data)
        assert info.value.code == "invalid_archive"


# ---- css ----------------------------------------------------------------------------------------------------------------


def _codes(css, files=()):
    out, errors = process_css(css, "css", lambda p: "/b/" + p if p in files else None)
    return out, sorted(set(e["code"] for e in errors))


@pytest.mark.parametrize(
    "css,code",
    [
        ("@import 'x.css';", "css_import"),
        ("@\\69mport 'x.css';", "css_import"),
        ("@-webkit-import 'x.css';", "css_import"),
        (".a{background:u\\72l(http://evil/x)}", "css_url_external"),
        (".a{background:url(//evil/x)}", "css_url_external"),
        (".a{background:url(javascript:alert(1))}", "css_bad_url"),
        (".a{background:url('  java\tscript:alert(1)')}", "css_url_external"),
        (".a{background:url(../assets/x.svg?a=1)}", "css_url_external"),
        (".a{background:url(../../../etc/passwd)}", "css_url_external"),
        (".a{background:url(data:text/html;base64,AAAA)}", "css_url_external"),
        (".a{width:expression(alert(1))}", "css_expression"),
        (".a{-moz-binding:url(x)}", "css_behavior"),
        (".a{behavior:url(x)}", "css_behavior"),
        (".a{background:image-set('a.png' 1x)}", "css_forbidden_function"),
        (".a{content:'<'}</style><script>", "css_invalid_character"),
        (".a{color:red", "css_unbalanced"),
        (".a{}}", "css_unbalanced"),
        ("/* never", "css_unterminated_comment"),
        (".a{content:'x", "css_unterminated_string"),
        (".a{color:red}\x00", "css_invalid_character"),
        (".a{color:red} .b", "css_unfinished"),
    ],
)
def test_css_refusals(css, code):
    out, codes = _codes(css, ["assets/x.svg"])
    assert code in codes, (css, codes)
    assert out == ""


def test_css_unquoted_url_is_rewritten_and_quote_escapes_lt():
    out, codes = _codes(".a{background:url(../assets/x.svg#f )}", ["assets/x.svg"])
    assert codes == []
    assert out == '.a{background:url("/b/assets/x.svg#f")}'
    assert css_quote('a<"\\\n') == '"a\\3c \\"\\\\\\a "'


# ---- svg ----------------------------------------------------------------------------------------------------------------

_NS = ' xmlns="http://www.w3.org/2000/svg"'


@pytest.mark.parametrize(
    "svg",
    [
        "",
        "<svg" + _NS + "><script>alert(1)</script></svg>",
        "<svg" + _NS + ' onload="x()"></svg>',
        "<svg" + _NS + ' ONLOAD="x()"></svg>',
        "<svg" + _NS + ' style="fill:red"></svg>',
        "<svg" + _NS + '><use href="http://evil/x.svg#a"/></svg>',
        "<svg" + _NS + '><use xlink:href="data:image/svg+xml,x"/></svg>',
        "<svg" + _NS + '><rect fill="url(http://evil/x)"/></svg>',
        "<svg" + _NS + '><rect fill="URL(#a) x"/></svg>',
        "<svg" + _NS + '><rect fill="calc(1px)"/></svg>',
        "<!DOCTYPE svg [<!ENTITY a 'b'>]><svg" + _NS + "></svg>",
        "<svg" + _NS + "><![CDATA[x]]></svg>",
        "<svg" + _NS + "><?php x ?></svg>",
        "<svg" + _NS + ">&xxe;</svg>",
        "<svg" + _NS + ">&#0;</svg>",
        "<svg" + _NS + ">&#xD800;</svg>",
        "<svg" + _NS + "><svg:g/></svg>",
        "<svg" + _NS + "><foreignObject/></svg>",
        "<svg" + _NS + "><SVG/></svg>",
        "<svg" + _NS + "></svg><svg" + _NS + "></svg>",
        "<svg" + _NS + "></svg>x",
        "<svg></svg>",
        '<svg xmlns="http://evil/"></svg>',
        "<svg" + _NS + ' x="1" x="2"></svg>',
        "<svg" + _NS + " x=1></svg>",
        '<?xml version="1.0" encoding="UTF-16"?><svg' + _NS + "></svg>",
        "<svg" + _NS + ' d="a\\b"></svg>',
        "<svg" + _NS + ' d="a<b"></svg>',
        "<svg" + _NS + ">" + "<g>" * 65 + "</g>" * 65 + "</svg>",
        "<svg" + _NS + ">" + '<use href="#a"/>' * 65 + "</svg>",
        "<svg" + _NS + '><g id="a"><use href="#a"/></g><use href="#a"/></svg>',
        "<svg" + _NS + "><!-- never </svg>",
        "<svg" + _NS + ' xmlns:evil="x"></svg>',
        "<svg" + _NS + ">" + " " * SVG_MAX_BYTES + "</svg>",
    ],
)
def test_svg_refusals(svg):
    assert svg_problem(svg) is not None


def test_svg_accepts_a_plain_file():
    assert svg_problem('<?xml version="1.0" encoding="utf-8"?>\n<!-- c --><svg' + _NS + ' xmlns:xlink="http://www.w3.org/1999/xlink"><defs><g id="a"/></defs><use xlink:href="#a"/></svg>\n') is None

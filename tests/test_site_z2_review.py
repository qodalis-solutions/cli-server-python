"""Items of the final Python review (the second pass included): the per-form submission option, the version meta, the sandboxed theme scripts, the site search, the MCP script
revision, the block pack facade, the data explorer caller, deleting versions, moving recipe flows and the paged submissions export."""

from __future__ import annotations

import pytest

from .test_site_forms import VALID, start  # noqa: F401  (fixture)


def test_a_form_takes_the_per_form_option_not_the_built_in_total(start):  # noqa: F811
    c = start()
    assert c.h.plugin.service.options.submissions_per_form_per_hour is None
    c.h.plugin.service.options.submissions_per_form_per_hour = 2
    assert [c.post(VALID, accept="application/json").status_code for _ in range(3)] == [201, 201, 429]

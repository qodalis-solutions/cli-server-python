"""``{{ secrets["prod/db"].password }}`` beside ``{{ secrets.NAME }}``: a field of a vault secret in a flow, a missing field unresolved like a missing secret."""

from __future__ import annotations

import pytest

from qodalis_cli_flows.secrets import SecretMasker, create_secret_resolver
from qodalis_cli_server_abstractions.expressions import evaluate, is_bare_secret_reference, parse_expression, render_template

VAULT = {"prod/db": "pw-default", "prod/db#username": "ann", "prod/db#password": "pw-default", "plain": "plain-value-1", "cfg#smtp.user": "u"}
RESOLVE = create_secret_resolver(env={}, service=lambda name: VAULT.get(name))


def ctx():
    masker = SecretMasker()
    return masker, {"secrets": masker.reader(RESOLVE)}


def test_recognizes_names_and_fields_as_the_bare_reference():
    for text in ('secrets.NAME', 'secrets["prod/db"]', 'secrets["prod/db"].password', 'secrets.db.password', 'secrets["prod/db"]["password"]'):
        assert is_bare_secret_reference(parse_expression(text)) is True, text
    for text in ('secrets["prod/db"].a.b', 'secrets["a"][x]', 'upper(secrets.NAME)', 'secrets.NAME + "x"', 'secrets'):
        assert is_bare_secret_reference(parse_expression(text)) is False, text


def test_reads_a_field_beside_the_whole_secret_and_the_first_round_form():
    _, context = ctx()
    assert evaluate('secrets["prod/db"].password', context) == "pw-default"
    assert evaluate('secrets["prod/db"].username', context) == "ann"
    assert evaluate('secrets["prod/db"]["username"]', context) == "ann"
    assert evaluate('secrets["prod/db"]', context) == "pw-default"
    assert evaluate("secrets.plain", context) == "plain-value-1"
    assert evaluate("secrets.cfg.smtp", context) is None
    assert render_template('u={{ secrets["prod/db"].username }} p={{ secrets["prod/db"].password }}', context) == "u=ann p=pw-default"


def test_a_missing_field_is_unresolved_like_a_missing_secret_and_every_value_read_is_masked():
    masker, context = ctx()
    assert evaluate('secrets["prod/db"].nope', context) is None
    assert evaluate('secrets["missing"].password', context) is None
    assert evaluate("secrets.missing", context) is None
    evaluate('secrets["prod/db"].username', context)
    evaluate('secrets["prod/db"].password', context)
    # a value under 4 characters is not masked (the rule of the masker), a longer one is
    assert masker.text("login ann / pw-default") == "login ann / ***"
    assert masker.text("x pw-default y") == "x *** y"


def test_a_secret_expression_that_is_more_than_a_field_is_still_refused():
    _, context = ctx()
    with pytest.raises(Exception, match="secrets can only be read"):
        evaluate('upper(secrets["prod/db"].password)', context)
    with pytest.raises(Exception, match="secrets can only be read"):
        evaluate('secrets["prod/db"].password + "x"', context)

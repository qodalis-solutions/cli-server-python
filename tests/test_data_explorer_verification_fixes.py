"""The verification fixes of 2026-12-27: one column rule for describe, browse and the query path (V1), credentials never
leave the data explorer (V3), a batch never reports success for statements that did not run (V6), exact numerics (V7)."""

from __future__ import annotations

from typing import Any

import pytest

from .data_explorer_fakes import ALICE, FullProvider, Harness, only
from qodalis_cli_server_abstractions import (
    DataExplorerBrowseRequest,
    DataExplorerField,
    DataExplorerLanguage as L,
    DataExplorerObjectDetails,
)

# ── V1: one rule for masked and dropped columns ─────────────────────

MASK_FORMS = ["email", "EMAIL", "users.email", "*.email", "USERS.EMAIL", "em*", "users.em*", "*.em*"]
DROP_FORMS = ["ssn", "SSN", "users.ssn", "*.ssn", "users.s*", "*.s*", "s*"]


class TestOneColumnRule:
    @pytest.mark.parametrize("rule", MASK_FORMS)
    async def test_browse_refuses_a_sort_on_a_masked_field_whatever_form_the_rule_has(self, rule: str) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), mask_columns=[rule])
        result = await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users", sort={"field": "email"}), ALICE)
        assert getattr(result, "error_code", None) == "masked_column", rule
        assert only(calls, "browse") == []
        described = await h.executor.describe_object("db", "users", ALICE)
        assert [f.name for f in described.fields if f.masked] == ["email"], rule

    @pytest.mark.parametrize("rule", DROP_FORMS)
    async def test_browse_fields_and_describe_leave_out_a_dropped_column_whatever_form_the_rule_has(self, rule: str) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), drop_columns=[rule])
        described = await h.executor.describe_object("db", "users", ALICE)
        assert "ssn" not in [f.name for f in described.fields], rule
        assert all("ssn" not in i.fields for i in described.indexes), rule
        await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users"), ALICE)
        assert "ssn" not in only(calls, "browse")[-1]["fields"], rule
        result = await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users", sort={"field": "ssn"}), ALICE)
        assert getattr(result, "error_code", None) is not None, rule

    @pytest.mark.parametrize("rule", ["contact.email", "*.email", "email", "contact.*"])
    async def test_a_document_source_masks_a_nested_field_by_the_same_rules(self, rule: str) -> None:
        class Docs(FullProvider):
            async def describe_object_async(self, obj: Any, context: Any) -> Any:
                return DataExplorerObjectDetails(source="", object=obj, fields=[DataExplorerField("_id", "id"), DataExplorerField("contact.email", "string")], indexes=[], references=[], properties=[])

        calls: list[dict[str, Any]] = []
        h = Harness(Docs(calls), language=L.JSON, mask_columns=[rule])
        result = await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users", sort={"field": "contact.email"}), ALICE)
        assert getattr(result, "error_code", None) == "masked_column", rule


# ── V7: a numeric of any length is bound exactly or refused, never a 500 ─

from qodalis_cli_server_abstractions import InvalidParameterError, exact_numeric_parameters  # noqa: E402


class TestHugeNumerics:
    @pytest.mark.parametrize("dialect", [None, "postgres", "mysql", "mssql", "sqlite"])
    @pytest.mark.parametrize("kind", ["integer", "decimal"])
    def test_a_number_of_more_than_4300_digits_is_an_invalid_parameter(self, dialect: str | None, kind: str) -> None:
        for text in ("0" * 5000 + "1", "9" * 5000, "-" + "1" * 4301, "1" * 4301 + ".5"):
            with pytest.raises(InvalidParameterError):
                exact_numeric_parameters({"n": text}, {"n": kind}, dialect)

    def test_a_long_number_that_fits_is_still_exact(self) -> None:
        assert exact_numeric_parameters({"n": "1" * 38}, {"n": "integer"}, "postgres") == {"n": int("1" * 38)}

    def test_a_mysql_decimal_with_more_than_30_places_is_refused_not_cut(self) -> None:
        with pytest.raises(InvalidParameterError):
            exact_numeric_parameters({"n": "0." + "1" * 40}, {"n": "decimal"}, "mysql")
        assert exact_numeric_parameters({"n": "0." + "1" * 30}, {"n": "decimal"}, "mysql")["n"] is not None


# ── Tokens: a full used-token set evicts, it does not refuse every write ─

from qodalis_cli_data_explorer import data_explorer_confirmation as confirmation  # noqa: E402


class TestFullUsedTokenSet:
    def _binding(self) -> Any:
        return confirmation.ConfirmationBinding(caller="alice", source="db", statements=["DELETE FROM t"], parameters={}, parameter_types=None)

    def test_expired_entries_are_evicted_first_then_the_oldest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(confirmation, "MAX_USED_TOKENS", 5)
        clock = [1_000_000.0]
        tokens = confirmation.ConfirmationTokens(now=lambda: clock[0])
        binding = self._binding()
        spent = []
        for _ in range(5):
            token = tokens.issue(binding)
            assert tokens.consume(token, binding)
            spent.append(token)
            clock[0] += 1000
        # full: a new token is still accepted, and the oldest entry made room
        fresh = tokens.issue(binding)
        assert tokens.consume(fresh, binding) and not tokens.consume(fresh, binding)
        assert len(tokens._used) == 5
        assert not tokens.consume(spent[-1], binding)  # a recent spent token is still refused
        # after the five minutes, the expired ones go first
        clock[0] += confirmation.CONFIRMATION_TTL_MS + 1
        later = tokens.issue(binding)
        assert tokens.consume(later, binding)
        assert len(tokens._used) == 1

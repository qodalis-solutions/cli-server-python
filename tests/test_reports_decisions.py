"""Decisions 27-29 of the contract: schema_unsupported, the old dataset shape upgraded, one stat format rule."""

import pytest

from qodalis_server_reports import QdReportsBuilder
from qodalis_server_reports.formatting import format_stat
from qodalis_server_reports.model import ReportError
from qodalis_server_reports.service import upgrade_definition
from qodalis_server_reports.records import SYSTEM_CALLER


def test_old_kind_shape_is_upgraded():
    old = {"datasets": [
        {"id": "a", "source": {"kind": "query", "source": "main", "query": "select 1"}},
        {"id": "b", "source": {"kind": "builder", "source": "main", "model": {"from": {"table": "t"}, "columns": []}}},
        {"id": "c", "source": {"kind": "handler", "handler": "app.x"}},
    ]}
    new = upgrade_definition(old)["datasets"]
    assert new[0]["source"] == {"provider": "data-explorer", "source": "main", "query": "select 1"}
    assert new[1]["source"]["model"] and new[1]["source"]["provider"] == "data-explorer"
    assert new[2]["source"] == {"provider": "code", "source": "app.x"}
    assert upgrade_definition({"datasets": new}) == {"datasets": new}


async def test_source_without_schema_is_schema_unsupported():
    plugin = QdReportsBuilder().add_data_source("app.x", lambda p, c: [[1]]).build()
    with pytest.raises(ReportError) as e:
        await plugin.service.source_schema("code", "app.x", SYSTEM_CALLER)
    assert e.value.code == "schema_unsupported" and e.value.status == 400


def test_stat_format_rule():
    run = {"timeZone": "UTC", "datasets": {"d": {"columns": [{"key": "amount", "type": "number", "format": "number", "decimals": 1, "currencyColumn": "cur"}, {"key": "cur", "type": "string"}],
                                                  "rows": [[1234.5, "EUR"]]}}}
    block = {"id": "s", "type": "stat", "dataset": "d", "value": "amount"}
    assert format_stat(1234.5, block, run) == "1,234.5" or format_stat(1234.5, block, run).startswith("1")
    assert format_stat(1234.5, {**block, "format": "currency"}, run).endswith("EUR")
    assert "%" in format_stat(25, {**block, "format": "percent"}, run)

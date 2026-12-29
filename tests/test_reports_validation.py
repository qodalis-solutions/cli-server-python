"""Definition validation and parameter resolution of the reports engine (ported from the Node reference tests)."""

import copy

import pytest

from qodalis_server_reports import ReportError, parse_instant, resolve_params, validate_definition

NOW = parse_instant("2026-12-19T10:30:00Z", "UTC")


def base():
    return {
        "id": "sales.weekly",
        "title": "Sales",
        "parameters": [{"key": "range", "label": "Range", "type": "dateRange", "default": "last-7-days"}],
        "datasets": [
            {
                "id": "daily",
                "source": {"provider": "data-explorer", "source": "main", "query": "select 1"},
                "columns": [{"key": "day", "type": "datetime"}, {"key": "amount", "type": "number"}],
            }
        ],
        "blocks": [
            {"id": "total", "type": "stat", "dataset": "daily", "value": "amount", "aggregate": "sum", "compare": "previous-period"},
            {"id": "trend", "type": "chart", "dataset": "daily", "width": 6, "chart": {"kind": "line", "x": "day", "bucket": "day", "series": [{"column": "amount"}]}},
        ],
    }


def invalid(definition):
    with pytest.raises(ReportError) as info:
        validate_definition(definition)
    e = info.value
    assert e.code == "invalid_definition"
    assert e.status == 400
    return {"path": str(e.extra["path"]), "message": e.message}


def test_accepts_a_valid_definition_and_defaults_origin_and_version():
    d = validate_definition(base())
    assert d["origin"] == "ui"
    assert d["version"] == 1


def test_keeps_origin_and_version_when_given():
    d = validate_definition({**base(), "origin": "code", "version": 4})
    assert (d["origin"], d["version"]) == ("code", 4)


def test_checks_the_id_pattern_and_required_fields():
    assert invalid({**base(), "id": "Bad Id"})["path"] == "id"
    assert invalid({**base(), "title": ""})["path"] == "title"
    assert invalid(None)["path"] == ""


def test_reserved_ids_are_refused():
    for id_ in ("categories", "preview", "compile", "sources", "import", "files", "runs"):
        assert invalid({**base(), "id": id_})["path"] == "id"


def test_requires_unique_ids():
    d = base()
    d["parameters"].append(dict(d["parameters"][0]))
    assert invalid(d)["path"] == "parameters[1].key"
    e = base()
    e["datasets"].append(dict(e["datasets"][0]))
    assert invalid(e)["path"] == "datasets[1].id"
    f = base()
    f["blocks"][1]["id"] = "total"
    assert invalid(f)["path"] == "blocks[1].id"


def test_checks_key_patterns():
    d = base()
    d["parameters"][0]["key"] = "1bad"
    assert invalid(d)["path"] == "parameters[0].key"
    e = base()
    e["datasets"][0]["id"] = "with space"
    assert invalid(e)["path"] == "datasets[0].id"


def test_blocks_reference_existing_datasets_and_columns():
    d = base()
    d["blocks"][0]["dataset"] = "nope"
    assert invalid(d)["path"] == "blocks[0].dataset"
    e = base()
    e["blocks"][0]["value"] = "missing"
    assert invalid(e)["path"] == "blocks[0].value"
    f = base()
    f["blocks"][1]["chart"]["series"][0]["column"] = "missing"
    assert invalid(f)["path"] == "blocks[1].chart.series[0].column"


def test_does_not_check_columns_of_a_dataset_whose_columns_are_unknown():
    d = base()
    del d["datasets"][0]["columns"]
    d["blocks"][0]["value"] = "anything"
    validate_definition(d)


def test_knows_the_output_columns_of_a_builder_dataset():
    d = base()
    d["datasets"] = [{"id": "b", "source": {"provider": "data-explorer", "source": "main", "model": {"from": {"table": "orders"}, "columns": [{"column": "total", "aggregate": "sum"}]}}}]
    d["blocks"] = [{"id": "s", "type": "stat", "dataset": "b", "value": "sum_total"}]
    validate_definition(d)
    d["blocks"][0]["value"] = "total"
    assert invalid(d)["path"] == "blocks[0].value"


@pytest.mark.parametrize("w", [0, 13, 1.5])
def test_limits_the_width_to_1_12(w):
    d = base()
    d["blocks"][1]["width"] = w
    assert invalid(d)["path"] == "blocks[1].width"


def test_width_12_is_fine():
    d = base()
    d["blocks"][1]["width"] = 12
    validate_definition(d)


def test_checks_chart_options():
    donut = base()
    donut["blocks"][1]["chart"] = {"kind": "donut", "x": "day", "series": [{"column": "amount"}, {"column": "amount"}]}
    assert invalid(donut)["path"] == "blocks[1].chart.series"
    combo = base()
    combo["blocks"][1]["chart"] = {"kind": "combo", "x": "day", "series": [{"column": "amount"}]}
    assert invalid(combo)["path"] == "blocks[1].chart.series"
    kind = base()
    kind["blocks"][1]["chart"]["series"][0]["kind"] = "bar"
    assert invalid(kind)["path"] == "blocks[1].chart.series[0]"
    horizontal = base()
    horizontal["blocks"][1]["chart"]["horizontal"] = True
    assert invalid(horizontal)["path"] == "blocks[1].chart.horizontal"
    empty = base()
    empty["blocks"][1]["chart"]["series"] = []
    assert invalid(empty)["path"] == "blocks[1].chart.series"
    bucket = base()
    bucket["blocks"][1]["chart"]["bucket"] = "decade"
    assert invalid(bucket)["path"] == "blocks[1].chart.bucket"


def test_compare_needs_exactly_one_date_range_parameter():
    none = base()
    none["parameters"] = []
    assert invalid(none)["path"] == "blocks[0].compare"
    two = base()
    two["parameters"].append({"key": "other", "label": "Other", "type": "dateRange"})
    assert invalid(two)["path"] == "blocks[0].compare"


def test_checks_the_text_template_compiles():
    d = base()
    d["blocks"].append({"id": "note", "type": "text", "markdown": "Rows: {{ datasets.daily.rowCount }}"})
    validate_definition(d)
    d["blocks"][2]["markdown"] = "{{ unclosed"
    assert invalid(d)["path"] == "blocks[2].markdown"


def test_checks_dataset_parameter_mappings():
    d = base()
    d["datasets"][0]["params"] = {"start": "range.from"}
    validate_definition(d)
    d["datasets"][0]["params"] = {"start": "range.middle"}
    assert invalid(d)["path"] == "datasets[0].params.start"
    d["datasets"][0]["params"] = {"start": "nope"}
    assert invalid(d)["path"] == "datasets[0].params.start"


def test_checks_enum_options():
    d = base()
    d["parameters"].append({"key": "kind", "label": "Kind", "type": "enum"})
    assert invalid(d)["path"] == "parameters[1].options"
    d["parameters"][1]["options"] = {"dataset": "nope", "value": "a", "label": "b"}
    assert invalid(d)["path"] == "parameters.kind.options.dataset"
    d["parameters"][1]["options"] = [{"value": "a", "label": "A"}]
    validate_definition(d)


def test_checks_a_default_against_its_parameter():
    d = base()
    d["parameters"][0]["default"] = "next-decade"
    assert invalid(d)["path"] == "parameters[0].default"


def test_does_not_modify_its_input():
    d = base()
    snapshot = copy.deepcopy(d)
    validate_definition(d)
    assert d == snapshot


class TestBuilderModels:
    @staticmethod
    def model(**m):
        d = base()
        d["datasets"] = [{"id": "b", "source": {"provider": "data-explorer", "source": "main", "model": {"from": {"table": "orders"}, "columns": [{"column": "id"}], **m}}}]
        d["blocks"] = []
        return d

    def test_accepts_a_well_formed_model(self):
        validate_definition(self.model(where=[{"column": "created_at", "op": "inRange", "value": {"param": "range"}}], limit=10))

    def test_rejects_unknown_operators_missing_columns_unknown_params_and_bad_limits(self):
        assert invalid(self.model(where=[{"column": "id", "op": "like", "value": 1}]))["path"] == "datasets[0].source.model.where[0]"
        assert invalid(self.model(columns=[]))["path"] == "datasets[0].source.model.columns"
        assert invalid(self.model(where=[{"column": "id", "op": "=", "value": {"param": "nope"}}]))["path"] == "datasets[0].source.model"
        assert invalid(self.model(limit=0))["path"] == "datasets[0].source.model.limit"
        assert invalid(self.model(where=[{"column": "id", "op": "between", "value": [1]}]))["path"] == "datasets[0].source.model.where[0]"

    def test_in_range_needs_a_date_range_parameter(self):
        d = self.model(where=[{"column": "created_at", "op": "inRange", "value": {"param": "range"}}])
        d["parameters"][0]["type"] = "string"
        del d["parameters"][0]["default"]
        assert invalid(d)["path"] == "datasets[0].source.model.where[0]"


# --- resolve_params ---

def run(parameters, input, tz="UTC"):
    return resolve_params({"parameters": parameters}, input, tz, NOW)


def fails(parameters, input, parameter):
    with pytest.raises(ReportError) as info:
        run(parameters, input)
    e = info.value
    assert e.code == "invalid_parameter"
    assert e.status == 400
    assert e.extra["parameter"] == parameter


def test_coerces_strings_from_a_query_string_or_param():
    r = run(
        [
            {"key": "n", "label": "n", "type": "number"},
            {"key": "i", "label": "i", "type": "integer"},
            {"key": "b", "label": "b", "type": "boolean"},
            {"key": "d", "label": "d", "type": "date"},
            {"key": "dt", "label": "dt", "type": "datetime"},
            {"key": "m", "label": "m", "type": "multiEnum", "options": [{"value": "a", "label": "A"}, {"value": "b", "label": "B"}]},
        ],
        {"n": "1.5", "i": "7", "b": "true", "d": "2026-12-01", "dt": "2026-12-01T10:00:00+02:00", "m": "a,b"},
    )
    assert r == {"n": 1.5, "i": 7, "b": True, "d": "2026-12-01", "dt": "2026-12-01T08:00:00.000Z", "m": ["a", "b"]}
    assert type(r["i"]) is int


def test_accepts_json_arrays_for_multi_enum_and_objects_for_date_range():
    r = run(
        [
            {"key": "m", "label": "m", "type": "multiEnum", "options": [{"value": "a", "label": "A"}]},
            {"key": "r", "label": "r", "type": "dateRange"},
        ],
        {"m": '["a"]', "r": '{"from":"2026-12-01","to":"2026-12-08"}'},
    )
    assert r == {"m": ["a"], "r": {"from": "2026-12-01T00:00:00.000Z", "to": "2026-12-08T00:00:00.000Z"}}


def test_resolves_date_range_dates_and_presets_in_the_time_zone():
    p = [{"key": "r", "label": "r", "type": "dateRange"}]
    assert run(p, {"r": {"from": "2026-12-01", "to": "2026-12-02"}}, "Europe/Chisinau") == {"r": {"from": "2026-11-30T22:00:00.000Z", "to": "2026-12-01T22:00:00.000Z"}}
    assert run(p, {"r": "yesterday"}, "Europe/Chisinau") == {"r": {"from": "2026-12-17T22:00:00.000Z", "to": "2026-12-18T22:00:00.000Z"}}
    assert run(p, {"r": "2026-12-01..2026-12-05"}) == {"r": {"from": "2026-12-01T00:00:00.000Z", "to": "2026-12-06T00:00:00.000Z"}}
    assert run([{**p[0], "default": "last-month"}], {}) == {"r": {"from": "2026-11-01T00:00:00.000Z", "to": "2026-12-01T00:00:00.000Z"}}


def test_uses_defaults_nulls_optional_parameters_and_requires_required_ones():
    assert run([{"key": "a", "label": "a", "type": "string", "default": "x"}, {"key": "b", "label": "b", "type": "number"}], {}) == {"a": "x", "b": None}
    fails([{"key": "a", "label": "A", "type": "string", "required": True}], {}, "a")


def test_rejects_wrong_types():
    fails([{"key": "n", "label": "n", "type": "number"}], {"n": "abc"}, "n")
    fails([{"key": "n", "label": "n", "type": "number"}], {"n": True}, "n")
    fails([{"key": "n", "label": "n", "type": "number"}], {"n": "1_000"}, "n")
    fails([{"key": "i", "label": "i", "type": "integer"}], {"i": "1.5"}, "i")
    fails([{"key": "b", "label": "b", "type": "boolean"}], {"b": "maybe"}, "b")
    fails([{"key": "d", "label": "d", "type": "date"}], {"d": "2026-13-40"}, "d")
    fails([{"key": "dt", "label": "dt", "type": "datetime"}], {"dt": "yesterday"}, "dt")
    fails([{"key": "r", "label": "r", "type": "dateRange"}], {"r": "next-year"}, "r")
    fails([{"key": "r", "label": "r", "type": "dateRange"}], {"r": {"from": "2026-12-09", "to": "2026-12-01"}}, "r")


def test_checks_min_max_and_enum_membership():
    fails([{"key": "n", "label": "n", "type": "number", "min": 1}], {"n": 0}, "n")
    fails([{"key": "n", "label": "n", "type": "integer", "max": 5}], {"n": 6}, "n")
    fails([{"key": "s", "label": "s", "type": "string", "max": 2}], {"s": "abc"}, "s")
    fails([{"key": "s", "label": "s", "type": "string", "min": 2}], {"s": "a"}, "s")
    fails([{"key": "e", "label": "e", "type": "enum", "options": [{"value": "a", "label": "A"}]}], {"e": "z"}, "e")
    fails([{"key": "m", "label": "m", "type": "multiEnum", "options": [{"value": "a", "label": "A"}]}], {"m": ["a", "z"]}, "m")
    run([{"key": "n", "label": "n", "type": "number", "min": 1, "max": 5}], {"n": 3})


def test_does_not_check_membership_against_options_taken_from_a_dataset():
    assert run([{"key": "e", "label": "e", "type": "enum", "options": {"dataset": "d", "value": "v", "label": "l"}}], {"e": "anything"}) == {"e": "anything"}


def test_rejects_an_unknown_time_zone():
    with pytest.raises(ReportError) as info:
        resolve_params({"parameters": []}, {}, "Mars/Phobos", NOW)
    assert info.value.code == "invalid_parameter"
    assert info.value.extra["parameter"] == "timeZone"


def test_a_text_range_with_a_timed_end_stays_exclusive():
    p = [{"key": "r", "label": "r", "type": "dateRange"}]
    assert run(p, {"r": "2026-12-01..2026-12-05T12:00:00Z"}) == {"r": {"from": "2026-12-01T00:00:00.000Z", "to": "2026-12-05T12:00:00.000Z"}}


class TestSourceShape:
    @staticmethod
    def with_source(source):
        d = base()
        d["datasets"][0]["source"] = source
        d["datasets"][0].pop("columns")
        d["blocks"] = []
        return d

    def test_accepts_provider_and_source_with_a_query_a_model_or_neither(self):
        validate_definition(self.with_source({"provider": "code", "source": "h"}))
        validate_definition(self.with_source({"provider": "data-explorer", "source": "main", "query": "select 1", "options": {"x": 1}}))
        validate_definition(self.with_source({"provider": "mongo-atlas.v2", "source": "m", "model": {"from": {"table": "t"}, "columns": [{"column": "a"}]}}))

    def test_rejects_a_bad_provider_a_missing_source_both_query_and_model_and_bad_options(self):
        assert invalid(self.with_source({"provider": "Bad Provider", "source": "x"}))["path"] == "datasets[0].source.provider"
        assert invalid(self.with_source({"source": "x"}))["path"] == "datasets[0].source.provider"
        assert invalid(self.with_source({"provider": "code", "source": ""}))["path"] == "datasets[0].source.source"
        model = {"from": {"table": "t"}, "columns": [{"column": "a"}]}
        assert invalid(self.with_source({"provider": "p", "source": "x", "query": "q", "model": model}))["path"] == "datasets[0].source"
        assert invalid(self.with_source({"provider": "p", "source": "x", "options": [1]}))["path"] == "datasets[0].source.options"
        assert invalid(self.with_source({"provider": "p", "source": "x", "model": {"from": {}, "columns": []}}))["path"] == "datasets[0].source.model.from"

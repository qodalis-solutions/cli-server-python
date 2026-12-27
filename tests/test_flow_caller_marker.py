"""A flow identity can only be made by the flows engine (spec 19.2): an auth object a host's adapter returns, or a plain ``CliCaller`` that names a ``flow``, is an
ordinary account, never a flow."""

from __future__ import annotations

from types import SimpleNamespace

from qodalis_cli.services.cli_plugin_command_executor import auth_of
import copy
import dataclasses
import pickle

from qodalis_cli_server_abstractions import CliCaller, is_flow_caller, mark_flow_caller
from qodalis_cli_tasks.controller import caller_from_auth

FLOW = {"id": "f1", "name": "nightly", "runId": "r1", "hops": 0}


def auth(**extra):
    return SimpleNamespace(user=SimpleNamespace(id="u1", name="ann"), permissions=["tasks:use"], **extra)


def test_an_auth_object_that_carries_a_flow_attribute_is_an_ordinary_account():
    caller = caller_from_auth(auth(flow=FLOW))
    assert caller.flow is None and caller.user_id == "u1" and caller.user_name == "ann"


def test_a_plain_cli_caller_that_names_a_flow_is_not_a_flow_in_the_executor():
    assert auth_of(CliCaller(user_id="flow:x", user_name="flow:x", permissions=[], flow=FLOW)).flow is None
    assert not is_flow_caller(CliCaller(user_id="a", user_name="a", flow=FLOW))


def test_the_engines_caller_reaches_the_tasks_service_as_the_flow():
    engine_caller = mark_flow_caller(CliCaller(user_id="flow:nightly", user_name="flow:nightly", permissions=["tasks:use"], flow=FLOW))
    assert is_flow_caller(engine_caller)
    ctx = auth_of(engine_caller)
    caller = caller_from_auth(ctx)
    assert caller.flow == FLOW and caller.user_name == "flow:nightly"


def test_a_copy_of_a_flow_caller_is_an_ordinary_account_by_every_copy_path():
    original = mark_flow_caller(CliCaller(user_id="flow:nightly", user_name="flow:nightly", permissions=["tasks:use"], flow=FLOW))
    assert is_flow_caller(original)
    copies = {
        "dataclasses.replace": dataclasses.replace(original),
        "replace with a change": dataclasses.replace(original, user_name="x"),
        "copy.copy": copy.copy(original),
        "copy.deepcopy": copy.deepcopy(original),
        "pickle": pickle.loads(pickle.dumps(original)),
        "construct from fields": CliCaller(**{f.name: getattr(original, f.name) for f in dataclasses.fields(original)}),
    }
    for name, duplicate in copies.items():
        assert not is_flow_caller(duplicate), name
        assert auth_of(duplicate).flow is None, name
    # the auth context the executor makes from the engine's caller is a flow's, its copies are not
    context = auth_of(original)
    assert context.flow == FLOW and caller_from_auth(context).flow == FLOW
    assert caller_from_auth(copy.copy(context)).flow is None
    assert caller_from_auth(dataclasses.replace(context)).flow is None

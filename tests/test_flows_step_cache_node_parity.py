"""The step cache key is the same text as on the Node server for the inputs found by review 8 (finding 5): numbers beyond a double, header values that are
objects, a command or url that is not text.  The expected requests were produced by the Node server's stepCacheRequest (plugins/flows/steps/step-cache.ts)
from the same JSON; they are kept here and not in the shared vectors file, which is a copy of Node's."""

from __future__ import annotations

import json

import pytest

from qodalis_server_flows.steps.step_cache import step_cache_request

# (kind, name, the config as JSON text, the request Node writes for it)
NODE_REQUESTS = [
    ('http', 'body big int', '{"url":"u","body":18446744073709551616}', '{"body":18446744073709552000,"headers":{},"method":"GET","url":"u"}'),
    ('http', 'body 1e21', '{"url":"u","body":1e21}', '{"body":1e+21,"headers":{},"method":"GET","url":"u"}'),
    ('http', 'body 400 digits', '{"url":"u","body":1' + '0' * 400 + '}', '{"body":null,"headers":{},"method":"GET","url":"u"}'),
    ('http', 'body nested', '{"url":"u","body":{"n":123456789012345678901234567890,"a":[1e400]}}', '{"body":{"a":[null],"n":1.2345678901234568e+29},"headers":{},"method":"GET","url":"u"}'),
    ('http', 'header int keys', '{"url":"u","headers":{"X":{"b":1,"2":2,"1":1}}}', '{"body":null,"headers":{"x":"{\\"1\\":1,\\"2\\":2,\\"b\\":1}"},"method":"GET","url":"u"}'),
    ('http', 'header unsorted keys', '{"url":"u","headers":{"X":{"b":{"z":1,"10":1,"9":1,"a":0},"a":2}}}', '{"body":null,"headers":{"x":"{\\"b\\":{\\"9\\":1,\\"10\\":1,\\"z\\":1,\\"a\\":0},\\"a\\":2}"},"method":"GET","url":"u"}'),
    ('http', 'header array', '{"url":"u","headers":{"X":[{"y":1,"x":2}],"Y":5}}', '{"body":null,"headers":{"x":"[{\\"y\\":1,\\"x\\":2}]","y":"5"},"method":"GET","url":"u"}'),
    ('http', 'url number', '{"url":1.0}', '{"body":null,"headers":{},"method":"GET","url":"1"}'),
    ('http', 'url true', '{"url":true}', '{"body":null,"headers":{},"method":"GET","url":"true"}'),
    ('command', 'command number', '{"command":1.0}', '{"args":null,"command":"1","input":null}'),
    ('command', 'command true', '{"command":true}', '{"args":null,"command":"true","input":null}'),
    ('command', 'command float', '{"command":1.5}', '{"args":null,"command":"1.5","input":null}'),
    ('command', 'command big', '{"command":1e21}', '{"args":null,"command":"1e+21","input":null}'),
    ('command', 'command array', '{"command":[1,null,"a"]}', '{"args":null,"command":"1,,a","input":null}'),
    ('command', 'command object', '{"command":{"a":1}}', '{"args":null,"command":"[object Object]","input":null}'),
]


@pytest.mark.parametrize("kind,name,config,expected", NODE_REQUESTS, ids=[r[1] for r in NODE_REQUESTS])
def test_the_request_of_a_cached_step_is_the_text_the_node_server_writes(kind, name, config, expected):
    assert step_cache_request(kind, json.loads(config)) == expected

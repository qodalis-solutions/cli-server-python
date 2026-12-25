"""The definition of an action written as YAML or JSON text (the terminal and MCP take text): the YAML uses ``continue_on_error`` and ``expect_status`` in
``run``, the JSON of the API ``continueOnError`` and ``expectStatus``; both are accepted."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions.definitions.definition_yaml import YamlTreeReader

from ..errors import FlowsError

__all__ = ["parse_action_text"]

_SNAKE = {"continue_on_error": "continueOnError", "expect_status": "expectStatus"}
_MAX = 256 * 1024


class _Reader(YamlTreeReader):
    def read_document(self, root: Any) -> Any:
        return {"value": self.to_js(root)}


def parse_action_text(text: Any) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise FlowsError.invalid_field("definition", "name the definition: YAML or JSON text")
    if len(text.encode("utf-8")) > _MAX:
        raise FlowsError(413, "too_large", "the definition is at most 256 KB")
    reader = _Reader()
    documents = reader.read_documents(text, _MAX)
    if reader.errors:
        raise FlowsError(400, "invalid_yaml", f"the definition is not valid YAML or JSON: {reader.errors[0]['message']}")
    parsed = documents[0]["value"] if documents else None
    if not isinstance(parsed, dict):
        raise FlowsError.invalid_field("definition", "the definition must be a map")
    if isinstance(parsed.get("run"), dict):
        parsed["run"] = {_SNAKE.get(k, k): v for k, v in parsed["run"].items()}
    return parsed

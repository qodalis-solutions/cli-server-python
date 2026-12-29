from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from .cli_server_output import CliServerOutput


class CliServerResponse(BaseModel):
    """Standardised response envelope returned by all CLI command endpoints."""

    exit_code: int = Field(alias="exitCode", default=0)
    outputs: list[CliServerOutput | dict[str, Any]] = Field(default_factory=list)
    """v1 output models, or blocks in their wire form (``dict``, output v2:
    build the response with ``model_construct`` so they are not validated
    into v1 models)."""

    model_config = {"populate_by_name": True}

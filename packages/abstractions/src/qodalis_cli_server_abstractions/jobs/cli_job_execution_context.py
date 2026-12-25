from __future__ import annotations

import abc
from typing import Any

from .cli_job_logger import ICliJobLogger


class ICliJobExecutionContext(abc.ABC):
    """Context provided to a job during execution."""

    @property
    @abc.abstractmethod
    def logger(self) -> ICliJobLogger:
        """Logger available to the job during execution."""
        ...

    @property
    @abc.abstractmethod
    def properties(self) -> dict[str, Any]:
        """The execution's own values (``JobExecution.properties``), e.g.
        ``context.properties["items"] = 32``; saved when the run ends,
        whatever its outcome."""
        ...

    @property
    def params(self) -> dict[str, Any]:
        """The values of the job's declared ``params``, checked, with the defaults applied (empty when it declares none)."""
        return {}

    @property
    def execution_id(self) -> "str | None":
        """The id of the execution this context belongs to (``None`` in a test run outside the history)."""
        return None

    @abc.abstractmethod
    def discard(self) -> None:
        """Leaves this run out of the history when it completes: for a
        frequent job whose run found nothing to do.  The job's last run is
        still updated.  Failed runs are always kept."""
        ...

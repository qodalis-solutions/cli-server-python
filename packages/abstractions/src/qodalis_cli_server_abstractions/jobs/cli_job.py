from __future__ import annotations

import abc
import asyncio

from .cli_job_execution_context import ICliJobExecutionContext


class ICliJob(abc.ABC):
    """Interface for a background job.

    Implementations should check ``cancellation_event.is_set()`` periodically
    and return early when cancellation is requested.
    """

    @property
    def params(self) -> "list[dict] | None":
        """The parameters a run may be given (a trigger or test with ``{params}``; the parameter model of the definitions package); the checked
        values, defaults applied, arrive in ``context.params``.  A job that declares none takes none."""
        return None

    @abc.abstractmethod
    async def execute_async(
        self,
        context: ICliJobExecutionContext,
        cancellation_event: asyncio.Event,
    ) -> None:
        """Run the job's work.

        Args:
            context: Execution context providing a logger and other services.
            cancellation_event: Set when the job should stop early.
        """
        ...

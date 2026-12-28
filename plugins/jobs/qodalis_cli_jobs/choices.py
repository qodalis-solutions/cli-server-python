"""``jobs``: the jobs of the server by id (what the ``jobs.trigger`` step takes), the name as label; for ``jobs:read``."""

from __future__ import annotations

from typing import Any, Callable

from qodalis_cli_server_abstractions.config import CliChoiceRegistration, CliConfigChoice


def create_jobs_choices(scheduler: Callable[[], Any]) -> list[CliChoiceRegistration]:
    def jobs(request: Any) -> list[CliConfigChoice]:
        registered = [(reg.id, reg.options.name or reg.id) for reg in scheduler().jobs.values()]
        return [CliConfigChoice(value=job_id, label=name, description=job_id) for job_id, name in sorted(registered, key=lambda t: t[1].lower())]

    return [CliChoiceRegistration(id="jobs", permission="jobs:read", provider=jobs)]

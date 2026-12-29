"""``jobs``: the jobs of the server by id (what the ``jobs.trigger`` step takes), the name as label; for ``jobs:read``."""

from __future__ import annotations

from typing import Any, Callable

from qodalis_server_abstractions.config import QdChoiceRegistration, QdConfigChoice


def create_jobs_choices(scheduler: Callable[[], Any]) -> list[QdChoiceRegistration]:
    def jobs(request: Any) -> list[QdConfigChoice]:
        registered = [(reg.id, reg.options.name or reg.id) for reg in scheduler().jobs.values()]
        return [QdConfigChoice(value=job_id, label=name, description=job_id) for job_id, name in sorted(registered, key=lambda t: t[1].lower())]

    return [QdChoiceRegistration(id="jobs", permission="jobs:read", provider=jobs)]

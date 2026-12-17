"""The jobs plugin's "needs attention" contributor: one ``warning`` per job with failed runs in the last 24 hours (the
rule of the Console jobs module's overview: a success rate below 100% over the decided runs; the five worst first)."""

from __future__ import annotations

import datetime
from urllib.parse import quote

from qodalis_cli_server_abstractions import CliAttentionItem, ICliAttentionProvider

from .cli_job_scheduler import CliJobScheduler
from .job_stats import collect_runs, compute_stats

#: Source of the items (the Console drops its own failing-jobs item when the server returns these).
JOBS_ATTENTION_SOURCE = "jobs"
#: Failing jobs listed, worst first (as the Console).
MAX_FAILING_JOBS = 5
WINDOW = datetime.timedelta(hours=24)
#: Runs read at most (the newest), as the Node server: a large execution table is never loaded whole.
MAX_RUNS = 5000


class JobsAttentionProvider(ICliAttentionProvider):
    source = JOBS_ATTENTION_SOURCE

    def __init__(self, scheduler: CliJobScheduler) -> None:
        self._scheduler = scheduler

    async def get(self) -> list[CliAttentionItem]:
        until = datetime.datetime.now(datetime.timezone.utc)
        since = until - WINDOW
        runs = await collect_runs(self._scheduler.query_executions, None, since, until, MAX_RUNS)
        names = {reg.id: reg.options.name for reg in self._scheduler.registrations.values()}
        jobs = compute_stats(runs, since, until, 1, names)["jobs"]
        failing = sorted(
            (j for j in jobs if j["successRate"] is not None and j["successRate"] < 1),
            key=lambda j: j["successRate"],
        )[:MAX_FAILING_JOBS]
        return [
            CliAttentionItem(
                id=f"jobs:{j['jobId']}", level="warning", title=j["jobName"],
                detail=f"{j['failed']} failed run{'' if j['failed'] == 1 else 's'} in the last 24 hours",
                count=j["failed"], time=j["lastFailureAt"],
                path=f"/jobs/{quote(j['jobId'], safe='')}", source=JOBS_ATTENTION_SOURCE,
            )
            for j in failing
        ]

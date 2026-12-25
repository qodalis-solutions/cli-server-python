"""The events the jobs plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration

JOBS_EVENTS: list[CliEventDeclaration] = [
    CliEventDeclaration('job:started', 'A job run started', 'Jobs', 'jobs:read', sample={'jobId': 'cleanup', 'executionId': 'e1'}),
    CliEventDeclaration(
        'job:completed', 'A job run completed', 'Jobs', 'jobs:read',
        sample={'jobId': 'cleanup', 'executionId': 'e1', 'duration': 1520},
    ),
    CliEventDeclaration(
        'job:failed', 'A job run failed', 'Jobs', 'jobs:read',
        sample={'jobId': 'cleanup', 'executionId': 'e1', 'error': 'boom'},
    ),
    CliEventDeclaration('job:cancelled', 'A job run was cancelled', 'Jobs', 'jobs:read', sample={'jobId': 'cleanup', 'executionId': 'e1'}),
    CliEventDeclaration(
        'job:timed_out', 'A job run exceeded its time limit', 'Jobs', 'jobs:read',
        sample={'jobId': 'cleanup', 'executionId': 'e1'},
    ),
    CliEventDeclaration(
        'job:retrying', 'A failed job run will be retried', 'Jobs', 'jobs:read',
        sample={'jobId': 'cleanup', 'executionId': 'e1', 'attempt': 1, 'maxRetries': 3, 'delayMs': 1000},
    ),
    CliEventDeclaration('job:paused', 'A job was paused', 'Jobs', 'jobs:read', sample={'jobId': 'cleanup', 'status': 'paused'}),
    CliEventDeclaration('job:resumed', 'A job was resumed', 'Jobs', 'jobs:read', sample={'jobId': 'cleanup', 'status': 'active'}),
    CliEventDeclaration('job:stopped', 'A job was stopped', 'Jobs', 'jobs:read', sample={'jobId': 'cleanup', 'status': 'stopped'}),
    CliEventDeclaration('job:triggered', 'A job was started by hand (API or MCP)', 'Jobs', 'jobs:read', sample={'jobId': 'cleanup'}),
    CliEventDeclaration('job:updated', "A job's settings were changed", 'Jobs', 'jobs:read', sample={'jobId': 'cleanup'}),
    CliEventDeclaration(
        'job:runs-deleted', 'One run or several runs of a job were deleted', 'Jobs', 'jobs:read',
        sample={'jobId': 'cleanup', 'count': 4},
    ),
]

#: The events of jobs defined at runtime.
JOB_DEFINITION_EVENTS: list[CliEventDeclaration] = [
    CliEventDeclaration('job:created', 'A job was defined at runtime (the Console, API, terminal or an import)', 'Jobs', 'jobs:read',
                        sample={'jobId': 'def:prune-flow-runs', 'name': 'prune-flow-runs', 'kind': 'command'}),
    CliEventDeclaration('job:deleted', 'A job defined at runtime was deleted', 'Jobs', 'jobs:read', sample={'jobId': 'def:prune-flow-runs', 'name': 'prune-flow-runs'}),
    CliEventDeclaration('job:source-error', 'A job definition source (job files) failed to load', 'Jobs', 'jobs:manage',
                        sample={'source': 'files', 'message': 'Jobs: source files: a.job.yaml: line 3, column 1: ...', 'startup': False}),
]

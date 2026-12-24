"""The events the users plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration

USERS_EVENTS: list[CliEventDeclaration] = [
    CliEventDeclaration('user:created', 'A user was created', 'Users', 'users:read', sample={'userId': 'u1', 'username': 'ann'}),
    CliEventDeclaration(
        'user:updated', "A user's profile, password, state or groups changed", 'Users', 'users:read',
        sample={'userId': 'u1', 'username': 'ann'},
    ),
    CliEventDeclaration('user:deleted', 'A user was deleted', 'Users', 'users:read', sample={'userId': 'u1', 'username': 'ann'}),
    CliEventDeclaration('group:created', 'A group was created', 'Users', 'groups:read', sample={'group': 'editors'}),
    CliEventDeclaration('group:updated', 'A group was changed', 'Users', 'groups:read', sample={'group': 'editors'}),
    CliEventDeclaration('group:deleted', 'A group was deleted', 'Users', 'groups:read', sample={'group': 'editors'}),
    CliEventDeclaration(
        'token:created', 'An API token was created', 'Users', 'tokens:read',
        sample={'tokenId': 't1', 'name': 'ci', 'userId': 'u1'},
    ),
    CliEventDeclaration(
        'token:revoked', 'An API token was revoked', 'Users', 'tokens:read',
        sample={'tokenId': 't1', 'name': 'ci', 'userId': 'u1'},
    ),
    CliEventDeclaration(
        'session:opened', 'A user signed in', 'Users', 'sessions:read',
        sample={'userId': 'u1', 'username': 'ann', 'sessionId': 's1'},
    ),
    CliEventDeclaration(
        'session:closed', 'A session ended (sign-out, expiry or kick)', 'Users', 'sessions:read',
        sample={'userId': 'u1', 'username': 'ann', 'sessionId': 's1'},
    ),
]

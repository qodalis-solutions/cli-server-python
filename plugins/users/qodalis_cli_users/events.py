"""The events the users plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration, event_fields

USERS_EVENTS: list[CliEventDeclaration] = [
    CliEventDeclaration(
        'user:created', 'A user was created', 'Users',
        audience={'permission': 'users:read'},
        schema=event_fields({'userId': 'string', 'username': 'string', 'actor': 'string'}),
        sample={'userId': 'u1', 'username': 'ann'},
    ),
    CliEventDeclaration(
        'user:updated', "A user's profile, password, state or groups changed", 'Users',
        audience={'permission': 'users:read'},
        schema=event_fields({'userId': 'string', 'username': 'string', 'actor': 'string'}),
        sample={'userId': 'u1', 'username': 'ann'},
    ),
    CliEventDeclaration(
        'user:deleted', 'A user was deleted', 'Users',
        audience={'permission': 'users:read'},
        schema=event_fields({'userId': 'string', 'username': 'string', 'actor': 'string'}),
        sample={'userId': 'u1', 'username': 'ann'},
    ),
    CliEventDeclaration(
        'group:created', 'A group was created', 'Users',
        audience={'permission': 'groups:read'},
        schema=event_fields({'group': 'string', 'actor': 'string'}),
        sample={'group': 'editors'},
    ),
    CliEventDeclaration(
        'group:updated', 'A group was changed', 'Users',
        audience={'permission': 'groups:read'},
        schema=event_fields({'group': 'string', 'actor': 'string'}),
        sample={'group': 'editors'},
    ),
    CliEventDeclaration(
        'group:deleted', 'A group was deleted', 'Users',
        audience={'permission': 'groups:read'},
        schema=event_fields({'group': 'string', 'actor': 'string'}),
        sample={'group': 'editors'},
    ),
    CliEventDeclaration(
        'token:created', 'An API token was created', 'Users',
        audience={'permission': 'tokens:read', 'user': True},
        schema=event_fields({'tokenId': 'string', 'name': 'string', 'userId': 'string', 'actor': 'string'}),
        sample={'tokenId': 't1', 'name': 'ci', 'userId': 'u1'},
    ),
    CliEventDeclaration(
        'token:revoked', 'An API token was revoked', 'Users',
        audience={'permission': 'tokens:read', 'user': True},
        schema=event_fields({'tokenId': 'string', 'name': 'string', 'userId': 'string', 'actor': 'string'}),
        sample={'tokenId': 't1', 'name': 'ci', 'userId': 'u1'},
    ),
    CliEventDeclaration(
        'session:opened', 'A user signed in', 'Users',
        audience={'permission': 'sessions:read'},
        schema=event_fields({'userId': 'string', 'username': 'string', 'sessionId': 'string', 'actor': 'string'}),
        sample={'userId': 'u1', 'username': 'ann', 'sessionId': 's1'},
    ),
    CliEventDeclaration(
        'session:closed', 'A session ended (sign-out, expiry or kick)', 'Users',
        audience={'permission': 'sessions:read'},
        schema=event_fields({'userId': 'string', 'username': 'string', 'sessionId': 'string'}),
        sample={'userId': 'u1', 'username': 'ann', 'sessionId': 's1'},
    ),
    CliEventDeclaration(
        'session-kicked', "A user's session was revoked: that user's sockets are told and closed", 'Users',
        audience={'user': True},
        schema=event_fields({'data': 'object'}),
        sample={'data': {'sessionId': 's1', 'reason': 'revoked'}},
        triggers=False,
    ),
]

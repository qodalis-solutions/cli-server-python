"""Qodalis CLI users plugin — user management, authentication, permissions,
sessions, groups and API tokens.  Its events are recorded in the audit plugin
(``qodalis_cli_audit``), which it mounts; ``AuditEntry``, ``AuditQueryOptions``,
``IAuditStore`` and ``InMemoryAuditStore`` are re-exported from there."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "👥"

from .cli_users_builder import CliUsersBuilder, CliUsersPlugin
from .errors import QcliGuardError, UsersApiError
from .models import (
    ApiToken,
    AuditEntry,
    AuditQueryOptions,
    Credentials,
    ExternalAuthAdapter,
    ExternalAuthResult,
    Group,
    QcliCaller,
    Session,
    SessionMetadata,
    TokenUsageProvider,
    User,
)
from .permissions import has_permission, merge_permissions, permission_matches
from .services.auth_service import (
    DEFAULT_SESSION_TIMEOUT_MS,
    HOST_TOKEN_REQUIRED,
    AuthContext,
    AuthService,
    AuthServiceOptions,
    SignInPolicy,
)
from .services.api_token_manager import (
    ApiTokenCreateOptions,
    ApiTokenManager,
    CreatedApiToken,
)
from .services.users_service import UsersService
from .server_protection import ServerProtectionMiddleware
from .shell_access import UsersShellAccess
from .stores.in_memory_api_token_store import InMemoryApiTokenStore
from .stores.in_memory_audit_store import InMemoryAuditStore
from .stores.in_memory_credential_store import InMemoryCredentialStore
from .stores.in_memory_group_store import InMemoryGroupStore
from .stores.in_memory_session_store import InMemorySessionStore
from .stores.in_memory_user_store import InMemoryUserStore
from .stores.interfaces import (
    IApiTokenStore,
    IAuditStore,
    ICredentialStore,
    IGroupStore,
    ISessionStore,
    IUserStore,
)

__all__ = [
    "ApiToken",
    "ApiTokenCreateOptions",
    "ApiTokenManager",
    "AuditEntry",
    "AuditQueryOptions",
    "AuthContext",
    "AuthService",
    "AuthServiceOptions",
    "CliUsersBuilder",
    "CliUsersPlugin",
    "CreatedApiToken",
    "HOST_TOKEN_REQUIRED",
    "Credentials",
    "ExternalAuthAdapter",
    "ExternalAuthResult",
    "Group",
    "IApiTokenStore",
    "IAuditStore",
    "ICredentialStore",
    "IGroupStore",
    "ISessionStore",
    "IUserStore",
    "InMemoryApiTokenStore",
    "InMemoryAuditStore",
    "InMemoryCredentialStore",
    "InMemoryGroupStore",
    "InMemorySessionStore",
    "InMemoryUserStore",
    "QcliCaller",
    "QcliGuardError",
    "Session",
    "ServerProtectionMiddleware",
    "SessionMetadata",
    "SignInPolicy",
    "TokenUsageProvider",
    "User",
    "UsersApiError",
    "UsersService",
    "UsersShellAccess",
    "has_permission",
    "merge_permissions",
    "permission_matches",
]

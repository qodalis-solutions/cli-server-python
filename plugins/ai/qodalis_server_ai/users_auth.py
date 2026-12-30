"""The auth provider of the turns over the users plugin: what an identity stored with a conversation is asked again with (``IQdServerAuth``).

The stored context is a dict (``userId``, ``userName``, ``permissions``, ``groups?``, ``sessionId?``, ``tokenId?``, ``serverAccess?``); this reads the
session or the API token, the account and its groups again and gives the context as it is now, or ``None`` when it ended (session ended or expired,
token revoked or expired, account disabled or gone, server access permission lost).  It never extends a session."""

from __future__ import annotations

from typing import Any, Optional


class UsersServerAuth:
    def __init__(self, users: Any) -> None:
        self._auth = users.auth

    @property
    def protect_server(self) -> bool:
        return bool(getattr(self._auth.server_access, "enforced", True))

    @staticmethod
    def _context(user: Any, groups: list[str], permissions: list[str], *, session_id: Optional[str] = None, token_id: Optional[str] = None, access: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {"userId": user.id, "userName": getattr(user, "username", None) or getattr(user, "name", None) or user.id, "permissions": list(permissions), "groups": list(groups),
                               "serverAccess": access}
        if session_id is not None:
            out["sessionId"] = session_id
        if token_id is not None:
            out["tokenId"] = token_id
        return out

    async def revalidate(self, context: dict[str, Any]) -> Optional[dict[str, Any]]:
        auth = self._auth
        token_id = context.get("tokenId")
        if token_id:
            record = await auth.api_token_store.get_token(token_id)
            # The token must still exist and belong to the person the turn runs as
            if record is None or record.user_id != context.get("userId"):
                return None
            try:
                fresh = await auth.context_for_api_token(record)
            except Exception:  # noqa: BLE001 - expired, or its user is gone
                return None
            if getattr(fresh, "is_host_token", False) or getattr(fresh.user, "must_change_password", False):
                return None
            return self._context(fresh.user, list(fresh.groups or []), list(fresh.permissions or []), token_id=token_id, access=auth.server_access.caller_has_access(list(fresh.permissions or [])))
        session_id = context.get("sessionId")
        if not session_id:
            return None
        session = await auth.session_store.get_session_by_id(session_id)
        if session is None or session.user_id != context.get("userId") or auth.is_expired(session):
            return None
        user = await auth.user_store.get_user(session.user_id)
        if user is None or user.disabled or user.must_change_password:
            return None
        groups = list(user.groups or [])
        permissions = await auth.effective_permissions(groups)
        return self._context(user, groups, permissions, session_id=session_id, access=auth.server_access.has_user_access(user, permissions))

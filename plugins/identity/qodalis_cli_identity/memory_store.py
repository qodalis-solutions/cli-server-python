"""The default store: links live in memory and are lost on a restart."""

from __future__ import annotations

from dataclasses import replace
from typing import Optional

from .model import ICliIdentityStore, IdentityLink, IdentityLinkConflictError


class InMemoryIdentityStore(ICliIdentityStore):
    def __init__(self) -> None:
        self._links: dict[str, IdentityLink] = {}

    async def find(self, provider: str, subject: str) -> Optional[IdentityLink]:
        for link in self._links.values():
            if link.provider == provider and link.subject == subject:
                return replace(link)
        return None

    async def list_for_user(self, user_id: str) -> list[IdentityLink]:
        return [replace(l) for l in sorted((l for l in self._links.values() if l.user_id == user_id), key=lambda l: l.created_at)]

    async def add(self, link: IdentityLink) -> IdentityLink:
        for l in self._links.values():
            if (l.provider == link.provider and l.subject == link.subject) or (l.user_id == link.user_id and l.provider == link.provider):
                raise IdentityLinkConflictError()
        self._links[link.id] = replace(link)
        return replace(link)

    async def touch(self, id: str, login: Optional[str], email: Optional[str], now: int) -> None:
        link = self._links.get(id)
        if link is None:
            return
        if login is not None:
            link.login = login
        if email is not None:
            link.email = email
        link.last_used_at = now

    async def remove(self, user_id: str, provider: str) -> bool:
        for id_, l in list(self._links.items()):
            if l.user_id == user_id and l.provider == provider:
                del self._links[id_]
                return True
        return False

    async def unlink(self, user_id: str, provider: str, keep_one: bool) -> str:
        # No await from the count to the delete: no other task runs in between
        mine = [l for l in self._links.values() if l.user_id == user_id]
        link = next((l for l in mine if l.provider == provider), None)
        if link is None:
            return "not_linked"
        if keep_one and len(mine) <= 1:
            return "last"
        del self._links[link.id]
        return "removed"

    async def count_for_user(self, user_id: str) -> int:
        return sum(1 for l in self._links.values() if l.user_id == user_id)

    async def remove_all_for_user(self, user_id: str) -> None:
        for id_, l in list(self._links.items()):
            if l.user_id == user_id:
                del self._links[id_]

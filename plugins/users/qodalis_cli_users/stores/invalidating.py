"""Stores that tell the principal cache about every change made through them: a user, group, session or token changed straight on the store (by the plugin's
services, or by host code using ``users.group_store``) takes effect at once on this copy, with no event to wait for.  Calls to the raw store the host kept a
reference to bypass this; the cache time (``principal_cache_seconds``) bounds those."""

from __future__ import annotations

import functools
from typing import Any, Callable, Optional

#: ``await invalidate({"token_hash"|"session_id"|"user_id"|"token_id": ..., "all": True})``
PrincipalInvalidation = Callable[[dict], Any]

_DROPS = "_qcli_invalidating_drops"
_PATCHED = "_qcli_invalidating_methods"


def _invalidating(store: Any, rules: dict[str, Callable[[tuple], dict]], drop: Callable[[], Optional[PrincipalInvalidation]]) -> Any:
    """Makes each method of ``rules`` on ``store`` itself tell ``drop`` what it touched after it has finished (succeeded or not).  The store keeps its identity,
    so every holder of it, host code included, is covered.  One store may serve several plugin instances: each registers its own drop, the methods are patched once."""
    drops = getattr(store, _DROPS, None)
    if drops is None:
        drops = []
        try:
            setattr(store, _DROPS, drops)
        except (AttributeError, TypeError):
            return store  # cannot be patched: the cache time bounds the delay
    drops.append(drop)
    patched = getattr(store, _PATCHED, None)
    if patched is None:
        patched = set()
        setattr(store, _PATCHED, patched)
    for name, rule in rules.items():
        original = getattr(store, name, None)
        if original is None or name in patched:
            continue

        def make(original: Callable, rule: Callable) -> Callable:
            @functools.wraps(original)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                try:
                    return await original(*args, **kwargs)
                finally:
                    # also when the call failed half way: dropping too much is safe, too little is not
                    for d in list(drops):
                        invalidate = d()
                        if invalidate is not None:
                            await invalidate(rule(args))

            return wrapper

        try:
            setattr(store, name, make(original, rule))
            patched.add(name)
        except (AttributeError, TypeError):
            pass
    return store


def invalidating_user_store(store: Any, drop: Callable[[], Optional[PrincipalInvalidation]]) -> Any:
    return _invalidating(store, {"update_user": lambda a: {"user_id": str(a[0])}, "delete_user": lambda a: {"user_id": str(a[0])}}, drop)


def invalidating_group_store(store: Any, drop: Callable[[], Optional[PrincipalInvalidation]]) -> Any:
    # A group's permissions or members are in everyone's principal
    return _invalidating(store, {"create_group": lambda a: {"all": True}, "update_group": lambda a: {"all": True}, "delete_group": lambda a: {"all": True}}, drop)


def invalidating_session_store(store: Any, drop: Callable[[], Optional[PrincipalInvalidation]]) -> Any:
    return _invalidating(store, {
        "delete_session": lambda a: {"token_hash": str(a[0])}, "delete_session_by_id": lambda a: {"session_id": str(a[0])},
        "delete_user_sessions": lambda a: {"user_id": str(a[0])}, "cleanup": lambda a: {"all": True},
    }, drop)


def invalidating_api_token_store(store: Any, drop: Callable[[], Optional[PrincipalInvalidation]]) -> Any:
    return _invalidating(store, {"delete_token": lambda a: {"token_id": str(a[0])}, "delete_user_tokens": lambda a: {"user_id": str(a[0])}}, drop)

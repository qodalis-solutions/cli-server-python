"""The identity plugin's contract: the provider (a sign-in provider is always its own plugin), the profile it returns, the
link of a person's account at a provider to a user, and the store of the links."""

from __future__ import annotations

import abc
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Union

#: The codes of the failures a person sees (``?identityError=<code>``); the Console and hosts translate them.
IDENTITY_ERROR_CODES = (
    "invalid_state",
    "access_denied",
    "provider_error",
    "not_allowed",
    "sign_up_disabled",
    "domain_not_allowed",
    "sign_up_refused",
    "account_disabled",
    "already_linked",
    "provider_already_linked",
    "rate_limited",
)

#: The id of a provider: ``github``, ``google``, ``my-sso``.
PROVIDER_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{1,31}\Z")

#: The icons the Console knows; any other name is shown as ``key``.
KNOWN_ICONS = ("github", "google", "microsoft", "gitlab", "apple", "key")


@dataclass
class IdentityProfile:
    """What a provider knows about the person once they signed in there."""

    #: Stable id at the provider (GitHub: the numeric id as a string), at most 255 characters.
    subject: str
    #: The handle there (``octocat``).
    login: Optional[str] = None
    #: Lower-cased; only when the provider says it is verified, else ``None``.
    email: Optional[str] = None
    name: Optional[str] = None
    #: ``https`` only.
    avatar_url: Optional[str] = None


class IdentityProviderError(Exception):
    """A provider failure with the code a person sees (``not_allowed``, ``provider_error``, ...).  Other failures are
    ``provider_error``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class AuthorizeContext:
    redirect_uri: str
    state: str
    #: PKCE challenge, S256.
    code_challenge: str


@dataclass
class ProfileContext:
    redirect_uri: str
    #: The callback's query (first value of each key).
    query: dict[str, str]
    code_verifier: str


class ICliIdentityProvider(abc.ABC):
    """An external sign-in provider.  A provider is always its own plugin: the identity plugin ships none."""

    #: ``^[a-z][a-z0-9-]{1,31}$``, unique per server.
    id: str
    #: ``GitHub``: the button reads "Continue with GitHub".
    title: str
    #: A known icon name (``github``, ``google``, ``microsoft``, ``gitlab``, ``apple``, ``key``); unknown reads as ``key``.
    icon: Optional[str] = None
    #: The config providers the provider brings (its settings), registered with the identity plugin's.
    config_providers: list[Any]

    @abc.abstractmethod
    def authorize_url(self, ctx: AuthorizeContext) -> Union[str, Awaitable[str]]:
        """The provider's authorize URL for this attempt."""

    @abc.abstractmethod
    async def profile(self, ctx: ProfileContext) -> IdentityProfile:
        """Exchanges the callback's query for the person's profile.  Raises :class:`IdentityProviderError`."""

    @abc.abstractmethod
    def configured(self) -> bool:
        """Whether the provider is configured (client id and secret present).  Unconfigured providers are not listed."""

    def enabled(self) -> bool:
        """Whether an administrator turned it on (the setting ``enabled``); disabled providers are not listed."""
        return True


@dataclass
class IdentityLink:
    """A person's account at a provider, linked to a user.  Timestamps are epoch milliseconds."""

    id: str
    user_id: str
    provider: str
    subject: str
    created_at: int
    last_used_at: int
    login: Optional[str] = None
    email: Optional[str] = None


class IdentityLinkConflictError(Exception):
    """``add`` refused: the (provider, subject) is linked already, or the user has a link for the provider."""

    def __init__(self, message: str = "identity link already exists") -> None:
        super().__init__(message)


class ICliIdentityStore(abc.ABC):
    """Where the links are kept: in memory (the Python users plugin has no database store)."""

    @abc.abstractmethod
    async def find(self, provider: str, subject: str) -> Optional[IdentityLink]: ...

    @abc.abstractmethod
    async def list_for_user(self, user_id: str) -> list[IdentityLink]:
        """Oldest first."""

    @abc.abstractmethod
    async def add(self, link: IdentityLink) -> IdentityLink:
        """Raises :class:`IdentityLinkConflictError` when (provider, subject) is taken or the user has a link for the provider."""

    @abc.abstractmethod
    async def touch(self, id: str, login: Optional[str], email: Optional[str], now: int) -> None:
        """Sets ``last_used_at``, and ``login`` and ``email`` when given (a value not given is kept)."""

    @abc.abstractmethod
    async def remove(self, user_id: str, provider: str) -> bool:
        """Removes the user's link for the provider; ``False`` when there was none."""

    @abc.abstractmethod
    async def unlink(self, user_id: str, provider: str, keep_one: bool) -> str:
        """Removes the user's link for the provider as **one atomic step** (the count and the delete cannot be split by a concurrent
        unlink): ``"removed"``, ``"not_linked"``, or ``"last"`` (``keep_one`` and it is the user's only link: nothing removed)."""

    @abc.abstractmethod
    async def count_for_user(self, user_id: str) -> int: ...

    async def remove_all_for_user(self, user_id: str) -> None:
        """Removes every link of the user (stores without a cascading foreign key)."""


#: The host hook of sign-up: ``False`` refuses (``sign_up_refused``); a dict ``{"groups"?, "name"?}`` changes the new user;
#: anything else allows.  Sync or async: ``hook(profile, provider_id)``.
IdentitySignUpHook = Callable[[IdentityProfile, str], Any]

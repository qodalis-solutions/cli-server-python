"""Removes credentials from an error message before it reaches a client, the audit log or a log line.

One scrubber serves every data explorer provider and the executor: a driver may put the connection string or an
``Authorization`` header into its message (``user:pass@`` in a URL, ``Password=`` in a connection string, a bearer token).
The rules are the Node server's."""

from __future__ import annotations

import re

_MASK = "***"

#: ``scheme://user:password@host``: the whole user info goes, up to the last ``@`` before the path (a password may hold one).
_URL_USER_INFO = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^/\s\"']*@", re.IGNORECASE)

#: ``password=value``, ``pwd: "value"``, ``token=value`` and the like, in connection strings, query strings and JSON text.
_KEY_VALUE = re.compile(
    r"([\"']?\b(?:password|passwd|pwd|pass|secret|client[_-]?secret|token|access[_-]?token|api[_-]?key|apikey|access[_-]?key"
    r"|account[_-]?key|shared[_-]?access[_-]?signature|sas|authorization)\b[\"']?\s*[=:]\s*)"
    r"(\"[^\"]*\"|'[^']*'|(?:Bearer|Basic|ApiKey)\s+[^\s;&,\"'}]+|[^;&\n\"'}]+)",
    re.IGNORECASE,
)

#: ``Bearer abc``, ``Basic abc``, ``ApiKey abc`` outside a key.
_SCHEME_TOKEN = re.compile(r"\b(Bearer|Basic|ApiKey)\s+[A-Za-z0-9._~+/=-]{4,}")


def scrub_secrets(text: str) -> str:
    """Masks credentials in a text.  Host names, ports and the rest of the message are kept so the error stays useful.

    Args:
        text: A message that may carry a connection string or a header.

    Returns:
        The text with every credential replaced by ``***``.  A value that is not a string is returned as it is.
    """
    if not isinstance(text, str) or text == "":
        return text
    text = _URL_USER_INFO.sub(lambda m: f"{m.group(1)}{_MASK}@", text)
    text = _KEY_VALUE.sub(lambda m: f"{m.group(1)}{_MASK}", text)
    return _SCHEME_TOKEN.sub(lambda m: f"{m.group(1)} {_MASK}", text)


__all__ = ["scrub_secrets"]

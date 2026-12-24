"""The cookie that carries one sign-in attempt from ``/start`` to ``/callback`` (contract 12, decisions 9 to 12).

Value ``v1.`` + base64url (no padding) of ``iv (12 bytes) || ciphertext || GCM tag (16 bytes)``: AES-256-GCM of the UTF-8 JSON
``{"state","verifier","provider","returnTo","mode","userId"?,"exp"}`` (keys in that order, no whitespace, ``exp`` epoch
milliseconds), additional authenticated data = the ASCII bytes of the cookie name.  Key: HKDF-SHA256 of the secret's UTF-8 bytes,
empty salt, info ``qcli-identity-cookie-v1``, 32 bytes."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from typing import Optional, Union

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

COOKIE_NAME = "qcli_identity"
COOKIE_PATH = "/api/v1/qcli/identity"
COOKIE_MAX_AGE_SECONDS = 600
#: HKDF-SHA256 ``info`` of the cookie key.
COOKIE_KEY_INFO = b"qcli-identity-cookie-v1"
#: Prefix of the sealed value.
COOKIE_VERSION = "v1."


@dataclass
class AttemptCookie:
    """What the cookie holds.  ``exp`` is epoch milliseconds."""

    state: str
    verifier: str
    provider: str
    return_to: str
    mode: str  # "signin" | "link"
    exp: int
    user_id: Optional[str] = None


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def derive_cookie_key(secret: Union[str, bytes]) -> bytes:
    """The AES-256 key: HKDF-SHA256 of the secret (a string is its UTF-8 bytes), empty salt, info ``qcli-identity-cookie-v1``."""
    ikm = secret.encode("utf-8") if isinstance(secret, str) else secret
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=COOKIE_KEY_INFO).derive(ikm)


#: Additional authenticated data of a sealed link intent, and of a sealed link confirmation code.
INTENT_AAD = "qcli_identity_intent"
LINK_AAD = "qcli_identity_link"


def seal(key: bytes, aad: str, payload: dict, iv: Optional[bytes] = None) -> str:
    """``v1.`` + base64url(iv || ciphertext || tag) of the JSON of ``payload``, AES-256-GCM, ``aad`` as additional authenticated data."""
    # ensure_ascii=False and compact separators: the bytes JSON.stringify writes
    plain = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    nonce = iv or os.urandom(12)
    sealed = AESGCM(key).encrypt(nonce, plain, aad.encode("ascii"))  # ciphertext || tag
    return COOKIE_VERSION + b64url(nonce + sealed)


def open_sealed(key: bytes, aad: str, value: Optional[str]) -> Optional[dict]:
    """The JSON object of a value sealed with the same ``aad``; ``None`` when it is not one, was tampered with or is not an object."""
    if not value or not value.startswith(COOKIE_VERSION):
        return None
    try:
        raw = b64url_decode(value[len(COOKIE_VERSION):])
        if len(raw) < 12 + 16:
            return None
        plain = AESGCM(key).decrypt(raw[:12], raw[12:], aad.encode("ascii"))
        p = json.loads(plain.decode("utf-8"))
    except (InvalidTag, ValueError, UnicodeDecodeError):
        return None
    return p if isinstance(p, dict) else None


def seal_cookie(key: bytes, payload: AttemptCookie, iv: Optional[bytes] = None) -> str:
    body: dict = {"state": payload.state, "verifier": payload.verifier, "provider": payload.provider, "returnTo": payload.return_to, "mode": payload.mode}
    if payload.user_id:
        body["userId"] = payload.user_id
    body["exp"] = payload.exp
    return seal(key, COOKIE_NAME, body, iv)


def open_cookie(key: bytes, value: Optional[str]) -> Optional[AttemptCookie]:
    """The payload of a sealed value; ``None`` when it is not one, was tampered with, or its shape is wrong."""
    p = open_sealed(key, COOKIE_NAME, value)
    if p is None:
        return None

    def text(v: object) -> bool:
        return isinstance(v, str) and len(v) > 0

    exp = p.get("exp")
    if not (text(p.get("state")) and text(p.get("verifier")) and text(p.get("provider")) and text(p.get("returnTo"))):
        return None
    if p.get("mode") not in ("signin", "link") or isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    if "userId" in p and not text(p["userId"]):
        return None
    return AttemptCookie(state=p["state"], verifier=p["verifier"], provider=p["provider"], return_to=p["returnTo"], mode=p["mode"],
                         exp=int(exp), user_id=p.get("userId"))


def read_cookie(header: Optional[str], name: str) -> Optional[str]:
    """The value of cookie ``name`` in a ``Cookie`` header."""
    if not header:
        return None
    for part in header.split(";"):
        i = part.find("=")
        if i > 0 and part[:i].strip() == name:
            return part[i + 1:].strip()
    return None


def _attributes(secure: bool) -> str:
    return f"Path={COOKIE_PATH}; HttpOnly; SameSite=Lax{'; Secure' if secure else ''}"


def set_cookie_header(value: str, secure: bool) -> str:
    """The ``Set-Cookie`` of an attempt: HttpOnly, SameSite=Lax, Secure on https, 10 minutes."""
    return f"{COOKIE_NAME}={value}; Max-Age={COOKIE_MAX_AGE_SECONDS}; {_attributes(secure)}"


def clear_cookie_header(secure: bool) -> str:
    """The ``Set-Cookie`` that removes the cookie."""
    return f"{COOKIE_NAME}=; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; {_attributes(secure)}"


def random_token() -> str:
    """32 random bytes, base64url (the ``state``, and the PKCE verifier)."""
    return b64url(os.urandom(32))


def pkce_challenge(verifier: str) -> str:
    """The PKCE S256 challenge of a verifier."""
    return b64url(hashlib.sha256(verifier.encode("utf-8")).digest())


def safe_equal(a: str, b: str) -> bool:
    """Constant-time string comparison (both sides are hashed first, so lengths do not leak)."""
    return hmac.compare_digest(hashlib.sha256(a.encode("utf-8")).digest(), hashlib.sha256(b.encode("utf-8")).digest())

"""Import (``.env`` and JSON files) and the encrypted export file of the vault (spec 1b.7).  Pure: nothing here reads or writes the vault.
Port of the Node ``secret-transfer.ts``; the export file is byte-identical across servers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Union

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from qodalis_cli_server_abstractions import CliSecretError

from .secret_crypto import utf8

SECRET_EXPORT_FORMAT = 1
SECRET_EXPORT_KDF = "pbkdf2-sha256"
SECRET_EXPORT_ITERATIONS = 600_000
SECRET_EXPORT_MIN_PASSPHRASE = 12
SECRET_EXPORT_CONTENT_TYPE = "application/vnd.qcli.secrets"
#: The most an import body or an export file may hold, in characters.
SECRET_TRANSFER_MAX_CHARS = 1_000_000

_TAG_BYTES = 16

# JavaScript's whitespace (``String.prototype.trim`` / regex ``\s``), which differs a little from Python's.
_WS = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_WS_CLASS = "[" + _WS + "]"


@dataclass
class ImportEntry:
    key: str
    value: str
    line: int


@dataclass(frozen=True)
class ImportError_:
    line: int
    reason: str


@dataclass
class ParsedEntries:
    entries: List[ImportEntry] = field(default_factory=list)
    errors: List[ImportError_] = field(default_factory=list)


_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
_EXPORT_PREFIX = re.compile("export" + _WS_CLASS)
_INLINE_COMMENT = re.compile(_WS_CLASS + "#")
_LINE_BREAK = re.compile(r"\r?\n")


def parse_env(content: str) -> ParsedEntries:
    """``.env`` text: ``KEY=value`` per line; an ``export `` prefix, blank lines and ``#`` comments are skipped; a value may be in double quotes
    (the escapes ``\\n \\r \\t \\" \\\\``), in single quotes (literal) or bare (an inline `` #`` comment ends it, the value is trimmed). A key that
    comes again replaces the earlier value (at the place of the first). A line that is none of these is an error with its line number, never its text."""
    result = ParsedEntries()
    if content.startswith("\ufeff"):
        content = content[1:]
    for index, raw in enumerate(_LINE_BREAK.split(content)):
        line = index + 1
        s = raw.strip(_WS)
        if s == "" or s.startswith("#"):
            continue
        if _EXPORT_PREFIX.match(s):
            s = s[6:].lstrip(_WS)
        eq = s.find("=")
        if eq < 1:
            result.errors.append(ImportError_(line, "not KEY=value"))
            continue
        key = s[:eq].strip(_WS)
        if not _ENV_KEY.fullmatch(key):
            result.errors.append(ImportError_(line, "invalid key"))
            continue
        rest = s[eq + 1 :].lstrip(_WS)
        if rest.startswith('"') or rest.startswith("'"):
            quote = rest[0]
            out: List[str] = []
            i = 1
            closed = False
            while i < len(rest):
                c = rest[i]
                if quote == '"' and c == "\\" and i + 1 < len(rest):
                    nxt = rest[i + 1]
                    out.append(_ESCAPES.get(nxt, "\\" + nxt))
                    i += 2
                    continue
                if c == quote:
                    closed = True
                    break
                out.append(c)
                i += 1
            if not closed:
                result.errors.append(ImportError_(line, "unterminated quote"))
                continue
            after = rest[i + 1 :].strip(_WS)
            if after != "" and not after.startswith("#"):
                result.errors.append(ImportError_(line, "text after the closing quote"))
                continue
            value = "".join(out)
        else:
            m = _INLINE_COMMENT.search(rest)
            value = (rest if m is None else rest[: m.start()]).strip(_WS)
        existing = next((e for e in result.entries if e.key == key), None)
        if existing is not None:
            existing.value = value
            existing.line = line
        else:
            result.entries.append(ImportEntry(key, value, line))
    return result


def _reject_constant(name: str) -> Any:
    raise ValueError(name)


def _js_number(v: Union[int, float]) -> str:
    """``String(number)`` for the numbers a JSON document holds."""
    if isinstance(v, float):
        if v == int(v) and abs(v) < 1e21:
            return str(int(v))
        r = repr(v)
        if "e" in r:
            mant, exp = r.split("e")
            sign = exp[0] if exp[0] == "-" else "+"
            r = f"{mant[:-2] if mant.endswith('.0') else mant}e{sign}{exp.lstrip('+-').lstrip('0')}"
        return r
    return str(v)


_ARRAY_INDEX = re.compile(r"0|[1-9][0-9]*")


def _js_key_order(keys: List[str]) -> List[str]:
    """Own-property order of a JavaScript object: integer-like keys ascending first, then the rest in insertion order."""
    ints = [k for k in keys if _ARRAY_INDEX.fullmatch(k) and int(k) < 2**32 - 1]
    return sorted(ints, key=int) + [k for k in keys if k not in set(ints)]


def entries_of_json(content: str) -> ParsedEntries:
    """A JSON file of ``{ "KEY": "value" }``: text, numbers and booleans are taken as text; anything else is an error naming the key."""
    if content.startswith("\ufeff"):
        content = content[1:]
    try:
        doc = json.loads(content, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return ParsedEntries(errors=[ImportError_(0, "not a JSON document")])
    if not isinstance(doc, dict):
        return ParsedEntries(errors=[ImportError_(0, "the document is not an object of key and value")])
    result = ParsedEntries()
    for i, key in enumerate(_js_key_order(list(doc.keys()))):
        value = doc[key]
        if isinstance(value, str):
            result.entries.append(ImportEntry(key, value, i + 1))
        elif isinstance(value, bool):
            result.entries.append(ImportEntry(key, "true" if value else "false", i + 1))
        elif isinstance(value, (int, float)):
            result.entries.append(ImportEntry(key, _js_number(value), i + 1))
        else:
            result.errors.append(ImportError_(i + 1, f"the value of {key} is not text"))
    return result


def import_name(key: str, folder: Optional[str], keep_names: bool) -> str:
    """The name an imported key gets: lower case with ``_`` as ``-`` (unless ``keep_names``), below the folder."""
    base = key if keep_names else key.lower().replace("_", "-")
    prefix = (folder or "").strip("/")
    return f"{prefix}/{base}" if prefix else base


def import_name_problem(name: str) -> Optional[str]:
    """Why the name an import would make is unusable; ``None`` when it is usable."""
    from qodalis_cli_server_abstractions.secrets import is_valid_secret_name

    return None if is_valid_secret_name(name) else "not a valid secret name"


# The export file


class SecretExportFileError(CliSecretError):
    """Every failure of opening a file is this one: the passphrase is wrong or the file is damaged (nothing says which)."""

    def __init__(self) -> None:
        super().__init__("invalid_export_file", "the file cannot be opened: the passphrase is wrong or the file is damaged")


#: PBKDF2 runs off the event loop; at most this many at once.
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="qcli-pbkdf2")


async def _derive(passphrase: str, salt: bytes, iterations: int) -> bytes:
    return await asyncio.get_running_loop().run_in_executor(_executor, hashlib.pbkdf2_hmac, "sha256", utf8(passphrase), salt, iterations, 32)


async def seal_export_file(plain: str, passphrase: str, random: Optional[Mapping[str, bytes]] = None) -> str:
    """The file: ``{format: 1, kdf: {name: 'pbkdf2-sha256', iterations: 600000, salt}, iv, data}`` (base64), ``data`` being AES-256-GCM of the
    JSON text with the 16-byte tag after the ciphertext, no additional data. ``random`` (``salt``, ``iv``) is for tests with fixed vectors."""
    random = random or {}
    salt = random.get("salt") or os.urandom(16)
    iv = random.get("iv") or os.urandom(12)
    key = await _derive(passphrase, salt, SECRET_EXPORT_ITERATIONS)
    data = AESGCM(key).encrypt(iv, utf8(plain), None)
    doc = {
        "format": SECRET_EXPORT_FORMAT,
        "kdf": {"name": SECRET_EXPORT_KDF, "iterations": SECRET_EXPORT_ITERATIONS, "salt": base64.b64encode(salt).decode("ascii")},
        "iv": base64.b64encode(iv).decode("ascii"),
        "data": base64.b64encode(data).decode("ascii"),
    }
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False)


_B64 = re.compile(r"[A-Za-z0-9+/]+={0,2}")


def _b64(v: Any, size: Optional[int] = None) -> Optional[bytes]:
    if not isinstance(v, str) or not _B64.fullmatch(v):
        return None
    body = v.rstrip("=")
    rem = len(body) % 4
    if rem == 1:  # Node ignores a dangling sixth bit
        body = body[:-1]
        rem = 0
    b = base64.b64decode(body + "=" * ((4 - rem) % 4))
    return None if size is not None and len(b) != size else b


def _is_int(v: Any, expected: int) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == expected


async def open_export_file(file: Union[str, Dict[str, Any]], passphrase: str) -> str:
    """Opens a file (its text or the parsed object); anything wrong (not JSON, another format, a changed byte, the wrong passphrase) raises
    :class:`SecretExportFileError`."""
    try:
        doc = json.loads(file) if isinstance(file, str) else file
        if not isinstance(doc, dict) or not _is_int(doc.get("format"), SECRET_EXPORT_FORMAT):
            raise ValueError("format")
        kdf = doc.get("kdf")
        if not isinstance(kdf, dict) or kdf.get("name") != SECRET_EXPORT_KDF or not _is_int(kdf.get("iterations"), SECRET_EXPORT_ITERATIONS):
            raise ValueError("format")
        salt = _b64(kdf.get("salt"))
        iv = _b64(doc.get("iv"), 12)
        data = _b64(doc.get("data"))
        if salt is None or len(salt) < 8 or len(salt) > 64 or iv is None or data is None or len(data) < _TAG_BYTES:
            raise ValueError("shape")
        key = await _derive(str(passphrase), salt, SECRET_EXPORT_ITERATIONS)
        return AESGCM(key).decrypt(iv, data, None).decode("utf-8", "replace")
    except Exception:
        raise SecretExportFileError() from None

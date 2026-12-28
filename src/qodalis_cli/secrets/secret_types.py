"""What a typed secret holds (spec 1b.1): checking the fields of each type, the canonical JSON the vault seals, addressing a field (``secret://name#field``)
and the public part of a certificate.  The same rules and bytes as the Node and .NET servers (the fixture sections ``secretFields``)."""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
from dataclasses import dataclass, field as _field
from typing import Any, Optional

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cryptography.x509.oid import NameOID

from qodalis_cli_server_abstractions import (
    CLI_SECRET_MAX_LARGE_BYTES,
    CLI_SECRET_MAX_VALUE_BYTES,
    SecretFieldsError,
    SecretTooLargeError,
)
from qodalis_cli_server_abstractions.js_compat import js_number_to_string, ordered_keys, utf16_length

from .secret_crypto import utf8


@dataclass
class SecretContent:
    """What a typed secret holds once checked: the fields in their stored order, the string that is sealed and what a record keeps in the clear."""

    type: str
    #: ``{ value }`` for text, ``{ $: document }`` for json, else the fields.
    fields: dict[str, Any]
    #: The string the envelope seals: the text, the canonical JSON of the document (json) or of the fields.
    sealed: str
    #: The names a list shows (``text`` none; ``json`` the top-level keys of an object).
    field_names: list[str] = _field(default_factory=list)
    certificate: Optional[dict[str, Any]] = None
    file: Optional[dict[str, Any]] = None


_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}\Z")
_MAX_KEYS = 100
_LOGIN_FIELDS = ["username", "password", "url", "notes"]
_CERTIFICATE_FIELDS = ["certificate", "privateKey", "chain", "passphrase"]
_FILE_FIELDS = ["content", "fileName", "contentType"]
_BASE64 = re.compile(r"^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?\Z")
_CONTENT_TYPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]*/[A-Za-z0-9][A-Za-z0-9.+_-]*\Z")
_PEM_CERTIFICATE = re.compile(r"-----BEGIN CERTIFICATE-----[\s\S]*?-----END CERTIFICATE-----")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ARRAY_INDEX = re.compile(r"^(0|[1-9][0-9]*)\Z")
_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


def secret_sealed_limit(type_: str) -> int:
    """The most the sealed string of a type may hold, in UTF-8 bytes."""
    return CLI_SECRET_MAX_LARGE_BYTES if type_ in ("certificate", "file") else CLI_SECRET_MAX_VALUE_BYTES


def _string(text: str) -> str:
    out = json.dumps(text, ensure_ascii=False)
    return _LONE_SURROGATE.sub(lambda m: "\\u%04x" % ord(m.group(0)), out) if _LONE_SURROGATE.search(out) else out


def canonical_json(value: Any) -> str:
    """The canonical JSON of a value: keys in insertion order (integer-like keys first, as JavaScript orders them), no whitespace, non-ASCII kept, numbers as
    JavaScript prints them (what every server seals)."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return js_number_to_string(value) if not (isinstance(value, float) and not math.isfinite(value)) else "null"
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(f"{_string(k)}:{canonical_json(value[k])}" for k in ordered_keys(value)) + "}"
    raise TypeError(f"not a JSON value: {type(value).__name__}")


def _is_record(v: Any) -> bool:
    return isinstance(v, dict)


def _keys_of_document(doc: Any) -> list[str]:
    """The names of the top-level keys of a document that is an object, else none."""
    return ordered_keys(doc) if isinstance(doc, dict) else []


# --- certificates -----------------------------------------------------------------------------------------------------------------------------------

#: The OpenSSL short names of the attributes a subject or an issuer usually holds (anything else prints as its dotted OID).
_SHORT_NAMES = {
    NameOID.COMMON_NAME: "CN", NameOID.COUNTRY_NAME: "C", NameOID.LOCALITY_NAME: "L", NameOID.STATE_OR_PROVINCE_NAME: "ST", NameOID.STREET_ADDRESS: "street",
    NameOID.ORGANIZATION_NAME: "O", NameOID.ORGANIZATIONAL_UNIT_NAME: "OU", NameOID.SERIAL_NUMBER: "serialNumber", NameOID.SURNAME: "SN", NameOID.GIVEN_NAME: "GN",
    NameOID.TITLE: "title", NameOID.EMAIL_ADDRESS: "emailAddress", NameOID.DOMAIN_COMPONENT: "DC", NameOID.USER_ID: "UID", NameOID.POSTAL_CODE: "postalCode",
    NameOID.BUSINESS_CATEGORY: "businessCategory", NameOID.JURISDICTION_COUNTRY_NAME: "jurisdictionC",
}


def _dn(name: x509.Name) -> str:
    """The RDNs in the order of the certificate as ``type=value`` joined by ``, ``."""
    return ", ".join(f"{_SHORT_NAMES.get(a.oid, a.oid.dotted_string)}={a.value}" for rdn in name.rdns for a in rdn)


def _iso(moment: Any) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _certificate_info(cert: x509.Certificate) -> dict[str, Any]:
    fingerprint = cert.fingerprint(hashes.SHA256()).hex().upper()
    return {
        "subject": _dn(cert.subject),
        "issuer": _dn(cert.issuer),
        "notBefore": _iso(cert.not_valid_before_utc),
        "notAfter": _iso(cert.not_valid_after_utc),
        "fingerprint256": ":".join(fingerprint[i:i + 2] for i in range(0, len(fingerprint), 2)),
    }


def _load_certificate(pem: str) -> Optional[x509.Certificate]:
    try:
        return x509.load_pem_x509_certificate(pem.encode("utf-8"))
    except Exception:  # noqa: BLE001 - anything that is not a readable PEM certificate
        return None


def _public_der(public_key: Any) -> bytes:
    return public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def _open_private_key(pem: str, passphrase: Optional[str]) -> Any:
    data = pem.encode("utf-8")
    try:
        return load_pem_private_key(data, passphrase.encode("utf-8") if passphrase else None)
    except TypeError:
        # A passphrase given for a key that is not encrypted is ignored (as OpenSSL does)
        return load_pem_private_key(data, None)


def _check_certificate(f: dict[str, Any], errors: dict[str, str]) -> Optional[dict[str, Any]]:
    """Checks a certificate secret: the certificate, its key (which must match, and open with the passphrase), the chain."""
    cert: Optional[x509.Certificate] = None
    if not isinstance(f.get("certificate"), str) or f["certificate"] == "":
        errors["certificate"] = "a PEM certificate is required"
    else:
        cert = _load_certificate(f["certificate"])
        if cert is None:
            errors["certificate"] = "not a PEM certificate that can be read"
    if "passphrase" in f and not isinstance(f["passphrase"], str):
        errors["passphrase"] = "must be text"
    if "privateKey" in f:
        if not isinstance(f["privateKey"], str):
            errors["privateKey"] = "must be a PEM private key"
        else:
            try:
                key = _open_private_key(f["privateKey"], f["passphrase"] if isinstance(f.get("passphrase"), str) else None)
                if cert is not None and _public_der(key.public_key()) != _public_der(cert.public_key()):
                    errors["privateKey"] = "does not match the certificate"
            except Exception:  # noqa: BLE001
                errors["privateKey"] = "not a PEM private key that can be read (an encrypted key needs its passphrase)"
    if "chain" in f:
        if not isinstance(f["chain"], str):
            errors["chain"] = "must be PEM text"
        else:
            blocks = _PEM_CERTIFICATE.findall(f["chain"])
            if not blocks or any(_load_certificate(b) is None for b in blocks):
                errors["chain"] = "must hold PEM certificates that can be read"
    return _certificate_info(cert) if cert is not None and "certificate" not in errors else None


# --- the fields of a type ---------------------------------------------------------------------------------------------------------------------------

def build_secret_content(type_: str, patch: Any, current: Optional[dict[str, Any]] = None) -> SecretContent:
    """Checks the fields of a secret of a type and makes what is sealed and what the record keeps in the clear.  ``patch`` is what the writer sends: with
    ``current`` (the stored fields) it is an update: a field in the patch replaces (a new one is appended after the existing ones), ``None`` removes one, a
    field left out keeps its value; a json document is replaced whole by ``{"$": document}``.  Raises :class:`SecretFieldsError` (the names of the fields,
    never a value) or :class:`SecretTooLargeError`."""
    errors: dict[str, str] = {}
    if not _is_record(patch):
        raise SecretFieldsError({"fields": "must be an object"})
    allowed = (
        _LOGIN_FIELDS if type_ == "login" else _CERTIFICATE_FIELDS if type_ == "certificate" else _FILE_FIELDS if type_ == "file"
        else ["$"] if type_ == "json" else ["value"] if type_ == "text" else None
    )
    # Merge, in order: the existing fields, then the new ones
    merged: dict[str, Any] = dict(current or {})
    for key, value in patch.items():
        if allowed is not None and key not in allowed:
            errors[key] = f"a {type_} secret has no such field"
            continue
        if type_ == "keyvalue" and not _KEY_PATTERN.match(key):
            errors[key] = "a key starts with a letter or _ and holds letters, digits and _ . - (at most 64 characters)"
            continue
        if value is None and type_ != "json":
            merged.pop(key, None)
        else:
            merged[key] = value
    field_names: list[str] = []
    certificate: Optional[dict[str, Any]] = None
    file: Optional[dict[str, Any]] = None
    sealed = ""

    if type_ == "text":
        if not isinstance(merged.get("value"), str):
            errors["value"] = "must be text"
        else:
            sealed = merged["value"]
    elif type_ == "json":
        if "$" not in merged:
            errors["$"] = "a JSON document is required"
        else:
            try:
                sealed = canonical_json(merged["$"])
            except (TypeError, ValueError):
                errors["$"] = "must be a JSON document"
            field_names = _keys_of_document(merged["$"])
    else:
        for key, value in merged.items():
            if key in errors:
                continue
            if type_ in ("login", "keyvalue") and not isinstance(value, str):
                errors[key] = "must be text"
        if type_ == "certificate":
            certificate = _check_certificate(merged, errors)
        if type_ == "file":
            content = merged.get("content")
            if not isinstance(content, str) or content == "":
                errors["content"] = "base64 content is required"
            elif not _BASE64.match(content):
                errors["content"] = "not valid base64"
            name = merged.get("fileName")
            if "fileName" in merged and (not isinstance(name, str) or name == "" or utf16_length(name) > 255 or re.search(r"[/\\]", name) or _CONTROL.search(name)):
                errors["fileName"] = "a file name has 1 to 255 characters, no / or \\ and no control characters"
            ctype = merged.get("contentType")
            if "contentType" in merged and (not isinstance(ctype, str) or not _CONTENT_TYPE.match(ctype)):
                errors["contentType"] = "must look like type/subtype"
            if "fileName" not in errors and "fileName" not in merged:
                merged["fileName"] = "file"
            if "contentType" not in errors and "contentType" not in merged:
                merged["contentType"] = "application/octet-stream"
        names = list(merged.keys())
        if type_ == "keyvalue" and len(names) > _MAX_KEYS:
            errors["fields"] = f"at most {_MAX_KEYS} keys"
        if not names and not errors:
            errors["fields"] = "at least one field is required"
        field_names = names
        if not errors:
            sealed = canonical_json(merged)
            if type_ == "file":
                try:
                    size = len(base64.b64decode(str(merged["content"]).encode("ascii"), validate=True))
                except (binascii.Error, ValueError):
                    size = 0
                file = {"fileName": str(merged["fileName"]), "contentType": str(merged["contentType"]), "size": size}
    if errors:
        raise SecretFieldsError(errors)
    limit = secret_sealed_limit(type_)
    if len(utf8(sealed)) > limit:
        raise SecretTooLargeError(f"a {type_} secret is at most {limit // 1024} KiB")
    return SecretContent(type_, {"value": sealed} if type_ == "text" else merged, sealed, field_names, certificate, file)


def fields_of_sealed(type_: str, sealed: str) -> Optional[dict[str, Any]]:
    """The fields object of a sealed string (``{ value }`` for text, ``{ $: document }`` for json), or ``None`` when it does not parse."""
    if type_ == "text":
        return {"value": sealed}
    try:
        parsed = json.loads(sealed)
    except ValueError:
        return None
    if type_ == "json":
        return {"$": parsed}
    return parsed if isinstance(parsed, dict) else None


def _text_of(value: Any) -> str:
    """A value of a document as text: a string as it is, anything else its JSON text."""
    return value if isinstance(value, str) else canonical_json(value)


def read_secret_field(type_: str, sealed: str, field: Optional[str] = None) -> Optional[str]:
    """The text a reference gives: without a field the text, a login's password, else the sealed JSON; with a field, that field of a typed secret (a json
    secret follows a dot path).  ``None`` when there is no such field."""
    if field is None:
        if type_ == "login":
            f = fields_of_sealed(type_, sealed)
            return f["password"] if f is not None and isinstance(f.get("password"), str) else None
        return sealed
    if field == "" or type_ == "text":
        return None
    f = fields_of_sealed(type_, sealed)
    if f is None:
        return None
    if type_ != "json":
        return f[field] if field in f and isinstance(f[field], str) else None
    node: Any = f["$"]
    for step in field.split("."):
        if step == "":
            return None
        if isinstance(node, list):
            if not _ARRAY_INDEX.match(step) or int(step) >= len(node):
                return None
            node = node[int(step)]
        elif isinstance(node, dict) and step in node:
            node = node[step]
        else:
            return None
    return _text_of(node)

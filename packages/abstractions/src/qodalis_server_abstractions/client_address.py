"""The address a rate limit counts, shared by the plugins that limit public requests (the site actions, the weather route; Node: ``client-address.ts``): an IPv6 address by
its /56 (one person holds billions of /64s), an IPv4-mapped one as IPv4.  Behind a reverse proxy every visitor has the proxy's address unless the server trusts the proxy
(``trust_proxy``): a host behind a proxy must configure that, or all visitors share one bucket."""

from __future__ import annotations

import re
from typing import Optional

_MAPPED = re.compile(r"::ffff:(\d+\.\d+\.\d+\.\d+)", re.IGNORECASE)
_HEX_PREFIX = re.compile(r"[0-9a-fA-F]+")


def _parse_hex(group: str) -> int:
    """``parseInt(group || '0', 16) || 0``."""
    found = _HEX_PREFIX.match(group or "0")
    return int(found.group(0), 16) if found else 0


def _v6_prefix(ip: Optional[str], bits: int) -> Optional[str]:
    if not ip:
        return ip
    mapped = _MAPPED.fullmatch(ip)
    if mapped:
        return mapped.group(1)
    if ":" not in ip:
        return ip
    head = ip.split("%")[0]
    left, _, right = head.partition("::")
    groups = left.split(":") if left else []
    tail = right.split(":") if right else []
    if "::" in head:
        full = [*groups, *(["0"] * max(0, 8 - len(groups) - len(tail))), *tail]
    else:
        full = groups
    numbers = [_parse_hex(g) for g in full]
    keep = [(g & 0xFF00 if bits == 56 and i == 3 else g) for i, g in enumerate(numbers[: 3 if bits == 48 else 4])]
    return ":".join(format(g, "x") for g in keep) + f"::/{bits}"


def ip_key(ip: Optional[str]) -> Optional[str]:
    """The address a limit counts: an IPv6 address by its /56 (one person holds billions of /64s), an IPv4-mapped one as IPv4."""
    return _v6_prefix(ip, 56)


def ip_wide_key(ip: Optional[str]) -> Optional[str]:
    """The wider bucket of an IPv6 address (its /48, what a home or an office is given); None for IPv4 (no second bucket)."""
    return _v6_prefix(ip, 48) if ip and ":" in ip and not _MAPPED.fullmatch(ip) else None

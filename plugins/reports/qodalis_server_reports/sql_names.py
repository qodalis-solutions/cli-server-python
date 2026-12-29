"""The ``@name`` parameters a SQL text uses (outside quotes, quoted identifiers and comments; ``@@`` variables are not parameters)."""

from __future__ import annotations

import re
from typing import List

_DOLLAR_TAG = re.compile(r"\$[A-Za-z_]*\$")
_WORD = re.compile(r"[A-Za-z0-9_]")


def sql_parameter_names(sql: str) -> List[str]:
    names: dict = {}
    n = len(sql)
    i = 0
    while i < n:
        c = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if c == "-" and nxt == "-":
            while i < n and sql[i] != "\n":
                i += 1
        elif c == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif c in ("'", '"', "`"):
            i += 1
            while i < n:
                if sql[i] == c:
                    if i + 1 < n and sql[i + 1] == c:
                        i += 2
                    else:
                        break
                elif sql[i] == "\\" and c not in ('"', "`"):
                    i += 2
                else:
                    i += 1
            i += 1
        elif c == "[":
            end = sql.find("]", i + 1)
            i = n if end < 0 else end + 1
        elif c == "$" and (m := _DOLLAR_TAG.match(sql, i)):
            tag = m.group(0)
            end = sql.find(tag, i + len(tag))
            i = n if end < 0 else end + len(tag)
        elif c == "@":
            if nxt == "@":
                i += 2
                while i < n and _WORD.match(sql[i]):
                    i += 1
            else:
                j = i + 1
                while j < n and _WORD.match(sql[j]):
                    j += 1
                if j > i + 1 and re.match(r"[A-Za-z_]", sql[i + 1]):
                    names[sql[i + 1:j]] = None
                i = j
        else:
            i += 1
    return list(names)

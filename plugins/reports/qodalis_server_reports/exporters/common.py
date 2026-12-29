from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from ..model import ReportError
from ..times import file_stamp, parse_instant


def export_file_name(run: Dict[str, Any], extension: str, part: Optional[str] = None) -> str:
    """``<report-id>-<yyyy-MM-dd-HHmm>.<ext>`` in the run's time zone (contract section 8); ``part`` adds a dataset or block id."""
    stamp = file_stamp(parse_instant(run["startedAt"], "UTC"), run["timeZone"])
    return f"{run['reportId']}{'-' + part if part else ''}-{stamp}.{extension}"


def visible_columns(columns: List[Dict[str, Any]], keys: Optional[List[str]] = None) -> List[Tuple[Dict[str, Any], int]]:
    """The columns a table shows (``(column, index)`` pairs): not hidden, in the given order when ``keys`` is set."""
    if keys:
        out = []
        index_of = {c["key"]: i for i, c in reversed(list(enumerate(columns)))}
        for k in keys:
            if k in index_of:
                out.append((columns[index_of[k]], index_of[k]))
        return out
    return [(c, i) for i, c in enumerate(columns) if not c.get("hidden")]


def require_dataset(run: Dict[str, Any], id_: str) -> Dict[str, Any]:
    ds = run["datasets"].get(id_)
    if ds is None:
        raise ReportError.of("not_found", f'the dataset "{id_}" is not in the run')
    return ds

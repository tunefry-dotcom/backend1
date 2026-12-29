"""Compare an uploaded royalty report with what is already saved.

Pure functions, no I/O: the import endpoint uses them to tell a repeat upload
from new or changed data before anything is written.
"""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal
from typing import Any

# (normalised song title, platform, month, year), one song_stats row
StatKey = tuple[str, str, str, int]

# Saved revenue comes back from PostgREST as a JSON float; ignore that noise.
_REVENUE_TOLERANCE = Decimal("0.000001")
LEGACY_PLATFORM = "Legacy Import"


def norm_title(title: str) -> str:
    return re.sub(r"\s+", " ", (title or "").strip().lower())


def _dec(value: Any) -> Decimal:
    return Decimal(str(value or 0))


def _row_key(row: dict[str, Any]) -> StatKey:
    return (norm_title(row.get("song_title") or ""), row.get("platform") or "",
            row.get("period_month") or "", int(row.get("period_year") or 0))


def compare_with_saved(
    groups: dict[StatKey, dict[str, Any]], saved_rows: list[dict[str, Any]], rate: Decimal,
) -> dict[str, Any]:
    """Sort the file's groups into new / same / changed against ``saved_rows``.

    Each entry carries the ``song_title`` to write. That is the spelling already
    saved, because the table's unique key is case-sensitive: writing
    "Jaan waleya" next to "Jaan Waleya" would count the song twice.
    ``not_in_file`` lists saved rows of the same months that the file lacks; they
    are only reported, since one month is often spread over several files.
    """
    saved: dict[StatKey, list[dict[str, Any]]] = {}
    spellings: dict[str, list[str]] = {}
    for row in saved_rows:
        saved.setdefault(_row_key(row), []).append(row)
        title = row.get("song_title") or ""
        known = spellings.setdefault(norm_title(title), [])
        if title not in known:
            known.append(title)

    result: dict[str, Any] = {"new": [], "same": [], "changed": []}
    for key, group in groups.items():
        title = group["song_title"]
        matches = saved.get(key, [])
        old = next((r for r in matches if r.get("song_title") == title), matches[0] if matches else None)
        known = spellings.get(key[0], [])
        entry = {
            "song_title": old["song_title"] if old else (title if title in known or not known else known[0]),
            "platform": key[1], "month": key[2], "year": key[3],
            "streams": group["streams"], "revenue": group["revenue_usd"] * rate,
            "old_streams": int(old.get("streams") or 0) if old else None,
            "old_revenue": _dec(old.get("revenue")) if old else None,
            "group": group,
        }
        if old is None:
            result["new"].append(entry)
        elif (entry["old_streams"] == entry["streams"]
              and abs(entry["old_revenue"] - entry["revenue"]) <= _REVENUE_TOLERANCE):
            result["same"].append(entry)
        else:
            result["changed"].append(entry)

    months = {(key[2], key[3]) for key in groups}
    result["not_in_file"] = [
        row for key, rows in saved.items()
        if key not in groups and (key[2], key[3]) in months and key[1] != LEGACY_PLATFORM
        for row in rows
    ]
    return result


def revenue_delta(comparison: dict[str, Any]) -> Decimal:
    """How much total_earned moves if the new and changed rows are saved."""
    return (sum((e["revenue"] for e in comparison["new"]), Decimal("0"))
            + sum((e["revenue"] - e["old_revenue"] for e in comparison["changed"]), Decimal("0")))


def fingerprint(email: str, rate: Decimal, comparison: dict[str, Any]) -> str:
    """Identify a previewed file + saved state, so a save applies only what was shown."""
    rows = [
        [kind, e["song_title"], e["platform"], e["month"], e["year"], e["streams"],
         f"{e['revenue']:.6f}", e["old_streams"],
         None if e["old_revenue"] is None else f"{e['old_revenue']:.6f}"]
        for kind in ("new", "same", "changed")
        for e in sorted(comparison[kind], key=lambda e: (e["song_title"], e["platform"], e["year"], e["month"]))
    ]
    return hashlib.sha256(json.dumps([email, str(rate.normalize()), rows]).encode()).hexdigest()

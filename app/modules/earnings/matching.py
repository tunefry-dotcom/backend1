"""Title matching between a user's releases (submissions) and their song_stats titles.

Pure functions only — no I/O. Artists type YouTube-style promo titles into the
upload form ("LUCKY THE RAPPER - SACHCHAI HINDI RAP SONG |") while DSP reports
carry the clean track name ("Sachchai"), and ``song_stats.submission_id`` is
NULL on ~97% of rows, so the link is resolved by title at read time.

Matching is always scoped to ONE user's own titles. Ambiguity resolves to
"unmatched" — never a guess, since these feed money figures.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

_BRACKETS = re.compile(r"\[[^\]]*\]|\([^)]*\)")
_NON_ALNUM = re.compile(r"[^0-9A-Za-zऀ-ॿ]+")

# (submission_id, slot_title, tokens)
Slot = tuple[str, str, list[str]]


def normalize_tokens(title: Any) -> list[str]:
    """Drop [..]/(..) groups, strip punctuation, uppercase, split into tokens."""
    s = _BRACKETS.sub(" ", str(title or ""))
    s = _NON_ALNUM.sub(" ", s).upper()
    return [t for t in s.split() if t]


def release_slots(submission: dict[str, Any]) -> list[Slot]:
    """Every title surface one release can be matched on.

    A single has ``song_title``; an album has ``album_name`` plus one
    ``songs[].song_title`` per track. Each is an independent slot so an album's
    tracks can bind separately.
    """
    sid = str(submission.get("id") or "")
    data = submission.get("data") or {}
    if not sid or not isinstance(data, dict):
        return []
    titles: list[str] = []
    primary = data.get("song_title") or data.get("album_name")
    if primary:
        titles.append(str(primary))
    for track in data.get("songs") or []:
        if isinstance(track, dict):
            t = track.get("song_title") or track.get("title")
            if t:
                titles.append(str(t))
    slots: list[Slot] = []
    for t in titles:
        toks = normalize_tokens(t)
        if toks:
            slots.append((sid, t, toks))
    return slots


def _contains(needle: list[str], haystack: list[str]) -> bool:
    n = len(needle)
    if n == 0 or n > len(haystack):
        return False
    return any(haystack[i:i + n] == needle for i in range(len(haystack) - n + 1))


def match_titles(
    stat_titles: Iterable[str],
    submissions: Iterable[dict[str, Any]],
) -> tuple[dict[str, str], list[str]]:
    """Bind each stat title to at most one submission.

    Returns ``(bindings, unmatched)`` where ``bindings`` maps stat_title ->
    submission_id. Longest stat title first; a stat title binds when its tokens
    appear contiguously in a slot, narrowed to the tightest fit. If more than
    one *submission* still qualifies it stays unmatched. A bound slot is
    consumed so ``SACHCHAI 2`` can't also claim the plain ``Sachchai`` release.
    """
    slots: list[Slot] = []
    for sub in submissions:
        slots.extend(release_slots(sub))

    used: set[tuple[str, str]] = set()  # (submission_id, slot_title)
    bindings: dict[str, str] = {}
    unmatched: list[str] = []

    ordered = sorted(
        {t for t in stat_titles if t},
        key=lambda t: (-len(normalize_tokens(t)), t),
    )
    for st in ordered:
        needle = normalize_tokens(st)
        if not needle:
            unmatched.append(st)
            continue
        cands = [
            s for s in slots
            if (s[0], s[1]) not in used and _contains(needle, s[2])
        ]
        if not cands:
            unmatched.append(st)
            continue
        tightest = min(len(s[2]) for s in cands)
        best = [s for s in cands if len(s[2]) == tightest]
        owners = {s[0] for s in best}
        if len(owners) != 1:
            unmatched.append(st)
            continue
        chosen = best[0]
        used.add((chosen[0], chosen[1]))
        bindings[st] = chosen[0]
    return bindings, unmatched

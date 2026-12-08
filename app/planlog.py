"""Pure one-line descriptions of plan edits/sessions for the app log.

The log is the only place an operator (or an agent reading it through the admin MCP
log tools) can see WHAT a plan generation / edit / confirmation actually did — the
report_logs row keeps the question and the summary, never the operations. Everything
here is formatting only: no DB, no I/O, never raises on a malformed op.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from typing import Iterable

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MAX_TEXT = 200


def _get(obj, key):
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def weekday(date_s) -> str:
    try:
        return _WEEKDAYS[dt.date.fromisoformat(str(date_s)).weekday()]
    except (TypeError, ValueError):
        return "?"


def clip(text, limit: int = MAX_TEXT) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def describe_op(op) -> str:
    """``add 2027-01-04(mon) strength tpl=931013083 week=None`` — one PlanOp (model or
    stored dict) as a single log-friendly line."""
    action = _get(op, "action") or "?"
    date = _get(op, "date")
    parts = [f"{action} {date}({weekday(date)})"]
    to_date = _get(op, "to_date")
    if to_date:
        parts.append(f"→ {to_date}({weekday(to_date)})")
    for key in ("type", "dist_km", "garmin_template_id", "week"):
        val = _get(op, key)
        if val is not None:
            parts.append(f"{'tpl' if key == 'garmin_template_id' else key}={val}")
    if action == "add" and _get(op, "week") is None:
        parts.append("week=None")
    if _get(op, "strength") is not None:
        parts.append("strength=custom")
    steps = _get(op, "steps")
    if steps:
        parts.append(f"steps={len(steps)}")
    if action == "swap_exercise":
        parts.append(f"{_get(op, 'from_category')}→{_get(op, 'to_category')}")
    desc = _get(op, "description")
    if desc:
        parts.append(f'"{clip(desc, 60)}"')
    return " ".join(parts)


def weekday_shape(workouts: Iterable) -> str:
    """``tue=easy×6 thu=strength×6 sun=long×6`` — which session types land on which
    weekday. The one-glance check that a plan respects the requested days."""
    counts: dict = defaultdict(lambda: defaultdict(int))
    for w in workouts:
        counts[weekday(_get(w, "date"))][_get(w, "type") or "?"] += 1
    order = {d: i for i, d in enumerate(_WEEKDAYS + ("?",))}
    out = []
    for day in sorted(counts, key=lambda d: order.get(d, 99)):
        types = ",".join(f"{t}×{n}" for t, n in sorted(counts[day].items()))
        out.append(f"{day}={types}")
    return " ".join(out) or "(empty)"

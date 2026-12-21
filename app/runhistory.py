"""Half a year of running for ``/deep``: weekly volume, per-run detail, every pain mark.

``/deep`` used to read the same ~two-week payload as the daily report, so a question like
"why does my shin always hurt" was answered from one run while the volume jump, the too-fast
intervals and the check-in that explained it sat in the database. This module shapes that
history for the prompt. Pure: no LLM, no network, no DB.

The weekly comparison is computed here rather than left to the model, and weeks without a run
are listed with zeros: a break is half of what makes the next week a jump.
"""
import datetime as dt
from typing import List, Optional

from app import rundynamics
from app.statutil import avg

# Long enough that a build-up is seen against the calm weeks before it: with 13 weeks the
# window once opened on the very week the volume tripled, and the report saw a steady line.
WEEKS = 26
BASE_WEEKS = 4            # a week is compared with the average of this many before it
MAX_RUNS = 40             # per-run detail stops here; the weekly totals still cover it all

# A week is a jump when it is both this many times its baseline and this much longer: 2 km
# after 1 km is a big ratio and no load at all.
JUMP_RATIO = 1.5
JUMP_MIN_KM = 3.0

# Faster than this over VEHICLE_MIN_KM in one stretch is a car with a forgotten watch in it,
# not a runner: 2:36/km is quicker than all but elite athletes hold for half a kilometre.
VEHICLE_PACE = 2.6
VEHICLE_MIN_KM = 0.5


def running_part(series: Optional[List[dict]]) -> Optional[dict]:
    """``{"km", "pace"}`` of the run up to the first vehicle stretch, or ``None`` when there
    isn't one. Everything after it is dropped: once the watch was left on, the slow bits in
    traffic look just like jogging."""
    pts = [p for p in (series or []) if p.get("d") is not None and p.get("p")]
    start = None
    for i, p in enumerate(pts):
        if p["p"] > VEHICLE_PACE:
            start = None
            continue
        if start is None:
            start = max(i - 1, 0)
        if p["d"] - pts[start]["d"] >= VEHICLE_MIN_KM:
            kept = pts[:start + 1]
            km = kept[-1]["d"]
            minutes = sum(b["p"] * (b["d"] - a["d"]) for a, b in zip(kept, kept[1:]))
            covered = km - kept[0]["d"]
            return {"km": round(km, 1),
                    "pace": round(minutes / covered, 2) if covered > 0 else None}
    return None


def _run(row: dict) -> dict:
    km, dur = row.get("dist_km"), row.get("dur_min")
    out = {"date": row["date"], "km": round(km, 1) if km else None,
           "pace_min_km": round(dur / km, 2) if km and dur else None,
           "avg_hr": row.get("avg_hr"), "max_hr": row.get("max_hr")}
    cut = running_part(row.get("series"))
    if cut:
        # The recorded averages include the drive, so the heart rate goes with it.
        out.update(km=cut["km"], pace_min_km=cut["pace"], avg_hr=None, vehicle_cut=True)
    dyn = rundynamics.session_dynamics(row.get("series")) or {}
    out["cadence"] = dyn.get("avg_cadence")
    subj = row.get("subjective") or {}
    out["rpe"] = subj.get("rpe")
    if subj.get("pain") is not None:
        out["pain"] = bool(subj["pain"])
        if subj["pain"]:
            out["pain_note"] = subj.get("note")
    steps = (row.get("step_match") or {}).get("steps") or []
    fast = [-s["delta_s"] for s in steps if not s.get("hit") and (s.get("delta_s") or 0) < 0]
    if fast:
        out["steps_faster_than_plan"] = f"{len(fast)}/{len(steps)}"
        out["fastest_step_s_per_km_over_plan"] = max(fast)
    return {k: v for k, v in out.items() if v is not None}


def _weeks(runs: List[dict], today: dt.date) -> List[dict]:
    monday = today - dt.timedelta(days=today.weekday())
    out = []
    for back in range(WEEKS - 1, -1, -1):
        start = monday - dt.timedelta(weeks=back)
        end = start + dt.timedelta(days=6)
        kms = [r.get("km") or 0.0 for r in runs
               if start.isoformat() <= r["date"] <= end.isoformat()]
        week = {"from": start.isoformat(), "to": end.isoformat(), "runs": len(kms),
                "km": round(sum(kms), 1), "longest_km": max(kms, default=0.0)}
        if len(out) >= BASE_WEEKS:
            week["prev4_avg_km"] = round(avg([w["km"] for w in out[-BASE_WEEKS:]]), 1)
        out.append(week)
    out[-1]["unfinished"] = True
    return out


def _jumps(weeks: List[dict]) -> List[dict]:
    """Weeks well above their own baseline: the comparison the answer hinges on, so it is
    made here and not left for the model to spot in a table."""
    out = []
    for w in weeks:
        base = w.get("prev4_avg_km")
        if base is None or w["km"] - base < JUMP_MIN_KM or w["km"] < base * JUMP_RATIO:
            continue
        out.append({"from": w["from"], "km": w["km"], "prev4_avg_km": base,
                    **({"times": round(w["km"] / base, 1)} if base else {})})
    return out


def window_start(today: dt.date) -> dt.date:
    """Monday of the oldest week in the window."""
    return today - dt.timedelta(days=today.weekday(), weeks=WEEKS - 1)


def build(rows: List[dict], *, today: dt.date) -> Optional[dict]:
    """The ``run_history`` prompt block from stored runs (oldest first), ``None`` without
    any."""
    runs = [_run(r) for r in rows if r.get("date")]
    if not runs:
        return None
    weeks = _weeks(runs, today)
    return {
        "weeks": weeks,
        "volume_jumps": _jumps(weeks),
        "km_this_week": weeks[-1]["km"],
        "runs": runs[-MAX_RUNS:],
        "pain_dates": [r["date"] for r in runs if r.get("pain")],
        "runs_without_checkin": sum(1 for r in runs if "pain" not in r),
    }

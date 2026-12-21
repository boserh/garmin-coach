"""/deep reads three months of running, not the daily report's two weeks."""
import datetime as dt
from unittest.mock import patch

import pytest

from app import runhistory
from app.analysis import prompts, reports
from app.analysis.cache import _cache_key
from app.analysis.client import CallStats

TODAY = dt.date(2026, 12, 21)   # a Monday


def _row(date, km, dur=None, **kw):
    return {"date": date, "dist_km": km, "dur_min": dur or km * 7, "avg_hr": 135, "max_hr": 150,
            "series": None, "subjective": None, "step_match": None, **kw}


def _series(*parts, step=0.1, cad=155):
    """``(km, pace)`` parts → an evenly spaced per-point series."""
    out, d = [], 0.0
    for km, pace in parts:
        for _ in range(round(km / step)):
            d += step
            out.append({"d": round(d, 2), "p": pace, "hr": 130, "cad": cad})
    return out


def test_weeks_include_the_empty_ones_and_carry_their_baseline():
    h = runhistory.build([_row("2026-09-28", 5), _row("2026-10-06", 5), _row("2026-10-11", 9.5)],
                         today=TODAY)
    weeks = h["weeks"]
    assert len(weeks) == runhistory.WEEKS
    assert weeks[0]["from"] == runhistory.window_start(TODAY).isoformat() == "2026-09-28"
    assert [w["km"] for w in weeks[:3]] == [5.0, 14.5, 0.0]
    assert weeks[4]["prev4_avg_km"] == pytest.approx(4.9)
    assert "prev4_avg_km" not in weeks[3]
    assert weeks[-1]["unfinished"] and weeks[-1]["from"] == "2026-12-21"


def test_a_watch_left_on_in_a_car_is_cut_from_the_run_and_the_week():
    ser = _series((8.6, 7.2), (1.2, 2.0), (0.3, 4.5), (0.9, 2.3))
    run = runhistory.build([_row("2026-12-20", 11.0, 64.7, series=ser)], today=TODAY)
    r = run["runs"][0]
    assert r["vehicle_cut"] and r["km"] == 8.6 and r["pace_min_km"] == 7.2
    assert "avg_hr" not in r
    assert run["weeks"][-2]["km"] == 8.6


def test_a_short_sprint_is_still_running():
    assert runhistory.running_part(_series((3, 7.0), (0.3, 2.5), (3, 7.0))) is None
    assert runhistory.running_part(None) is None


def test_pain_cadence_and_too_fast_steps_travel_with_the_run():
    steps = [{"hit": False, "delta_s": -27}, {"hit": False, "delta_s": 20}, {"hit": True}]
    h = runhistory.build([
        _row("2026-10-18", 10, subjective={"rpe": 2, "pain": False}),
        _row("2026-10-21", 6.8, series=_series((6.8, 6.7), cad=157),
             subjective={"rpe": 7, "pain": True, "note": "гомілка"},
             step_match={"steps": steps}),
        _row("2026-12-21", 6),
    ], today=TODAY)
    fine, hurt, silent = h["runs"]
    assert fine["pain"] is False
    assert (hurt["pain_note"], hurt["cadence"], hurt["steps_faster_than_plan"]) == (
        "гомілка", 157, "1/3")
    assert "pain" not in silent      # no check-in is not "no pain"
    assert h["pain_dates"] == ["2026-10-21"] and h["runs_without_checkin"] == 1


def test_no_runs_no_block():
    assert runhistory.build([], today=TODAY) is None


def test_the_history_is_part_of_the_cache_key():
    base = _cache_key({}, "q", "m", today="2026-12-21")
    assert base == _cache_key({}, "q", "m", today="2026-12-21", run_history=None)
    assert base != _cache_key({}, "q", "m", today="2026-12-21", run_history={"runs": []})


@pytest.mark.parametrize("deep", [True, False])
async def test_only_deep_gets_the_history(session, deep):
    from app.db.models import ActivityRecord

    uid = 990 + deep
    session.add(ActivityRecord(user_id=uid, activity_id=77000 + deep, date="2026-10-21",
                               type="running", dist_km=6.8, dur_min=45.9))
    session.add(ActivityRecord(user_id=uid, activity_id=77100 + deep, date="2026-10-22",
                               type="running", dist_km=3.0, dur_min=20.0, is_hidden=True))
    await session.commit()
    seen = {}

    def fake(*args, **kw):
        seen.update(kw)
        return "ok", CallStats(kind="deep", model="m")

    with patch.object(reports, "analyze_with_stats", fake):
        await reports.run_analysis(session, {"daily": [], "recent_activities": []}, user_id=uid,
                                   question=f"q{deep}", deep=deep, today=TODAY)
    if deep:
        assert [r["km"] for r in seen["run_history"]["runs"]] == [6.8]
    else:
        assert "run_history" not in seen


def test_the_prompt_forbids_more_running_while_it_hurts():
    text = prompts.daily_system({"run_history": {"runs": [1]}})
    assert "Не радь тижневого обсягу, більшого за" in text
    assert "а не «не боліло»" in text


def test_the_report_names_metrics_in_ukrainian():
    assert "recovery_time -\n  час відновлення" in prompts.daily_system({})

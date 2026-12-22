"""Things the daily report kept saying although the prompt forbade them, now decided in code."""
import datetime as dt

import pytest

from app import baselines
from app.analysis import prompts
from app.analysis.reports import _run_ahead

TODAY = dt.date(2026, 12, 21)
RUN_TODAY = {"date": "2026-12-21", "type": "running"}


def _norm(key, cur, band, recent=None):
    entry = {"cur": cur, "p50": sum(band) / 2, "band": band, "n": 90,
             "pos": baselines._position(cur, *band)}
    if recent:
        entry["recent"] = {"p50": sum(recent) / 2, "band": recent, "n": 28, "days": 28}
        entry["pos_recent"] = baselines._position(cur, *recent)
    return {"window_days": 90, "recent_days": 28, "metrics": {key: entry}}


def test_one_point_outside_the_band_is_normal_and_brings_no_band():
    """The real line: "Body Battery 45, below your usual 46-57"."""
    src = _norm("bb_charged", 45, [46, 57], recent=[46, 57])
    m = baselines.for_report(src)["metrics"]["bb_charged"]
    assert m["pos"] == m["pos_recent"] == "normal"
    assert not {"band", "p50", "recent"} & set(m)     # no median to compare with either
    assert src["metrics"]["bb_charged"]["pos"] == "low"      # the detectors' copy is untouched


def test_a_real_deviation_keeps_its_band():
    m = baselines.for_report(_norm("stress_avg", 32, [22, 28], recent=[23, 28]))
    m = m["metrics"]["stress_avg"]
    assert m["pos_recent"] == "high" and m["recent"]["band"] == [23, 28] and m["band"] == [22, 28]


def test_every_metric_has_a_margin():
    assert set(baselines._EDGE_MARGIN) == set(baselines._METRICS)
    assert baselines.for_report(None) is None


@pytest.mark.parametrize("plan, expected", [
    ([{"date": "2026-12-29", "type": "easy"}], False),      # next run is a week away
    ([{"date": "2026-12-22", "type": "strength"}], False),
    ([{"date": "2026-12-22", "type": "easy"}], True),
    ([{"date": "2026-12-21", "type": "long"}], True),
])
def test_weather_needs_a_planned_run_today_or_tomorrow(plan, expected):
    assert _run_ahead(plan, {"planned_runs": [{"date": "2026-12-21"}]}, TODAY) is expected


def test_without_a_plan_the_calendar_decides_and_a_done_run_is_not_ahead():
    cal = {"planned_runs": [{"date": "2026-12-21"}], "recent_activities": []}
    assert _run_ahead(None, cal, TODAY)
    assert not _run_ahead(None, {**cal, "recent_activities": [RUN_TODAY]}, TODAY)
    assert not _run_ahead(None, {"planned_runs": [], "recent_activities": []}, TODAY)


@pytest.mark.parametrize("run_date, sent", [("2026-12-29", False), ("2026-12-22", True)])
async def test_the_forecast_reaches_the_analyst_only_with_a_run_ahead(session, monkeypatch,
                                                                    run_date, sent):
    from app.analysis import reports
    from app.analysis.client import CallStats
    from app.db.models import PlannedWorkout, TrainingPlan

    uid = 870 + sent
    plan = TrainingPlan(user_id=uid, goal="general", status="active")
    session.add(plan)
    await session.flush()
    session.add(PlannedWorkout(plan_id=plan.id, date=run_date, type="easy", dist_km=4.0,
                               status="planned"))
    await session.commit()
    wx, seen = {"t_max_c": 8, "summary": "мряка"}, []

    def fake(*args, **kw):
        seen.extend(args)
        return "ok", CallStats(kind="morning", model="m")

    monkeypatch.setattr(reports, "analyze_with_stats", fake)
    await reports.run_analysis(session, {"daily": [], "recent_activities": [RUN_TODAY],
                                         "planned_runs": []},
                               user_id=uid, kind="morning", weather=wx, today=TODAY)
    assert (wx in seen) is sent


def test_an_announced_trip_is_not_proof_of_training():
    assert "Говори про навантаження відпустки ЛИШЕ з recorded" in prompts.AWAY_BLOCK


def test_todays_half_day_stress_is_not_the_day():
    """Live case: at 8 am the report compared a night's average (17) with a full-day norm
    (22-28), called the body calm and withdrew the stress alert."""
    days = [{"date": (TODAY - dt.timedelta(days=n)).isoformat(), "stress_avg": 25,
             "hrv_avg": 45} for n in range(30, 1, -1)]
    days += [{"date": "2026-12-20", "stress_avg": 32, "hrv_avg": 45},
             {"date": "2026-12-21", "stress_avg": 17, "hrv_avg": 46}]
    rows = baselines.without_partial_day(days, TODAY)
    m = baselines.compute_baselines(rows)["metrics"]
    assert (m["stress_avg"]["cur"], m["stress_avg"]["stale_days"]) == (32, 1)
    assert m["hrv_avg"]["cur"] == 46 and "stale_days" not in m["hrv_avg"]
    assert days[-1]["stress_avg"] == 17


def test_the_raw_day_in_the_prompt_loses_it_too():
    from app.analysis.cache import _as_dict

    day = {"stress_avg": 17, "stress_max": 39, "bb_drained": 1, "hrv_avg": 45}
    out = _as_dict({"daily": [{"date": "2026-12-21", **day}, {"date": "2026-12-20", **day}]},
                   today="2026-12-21")["daily"]
    assert out[0]["stress_avg"] is out[0]["stress_max"] is out[0]["bb_drained"] is None
    assert out[0]["hrv_avg"] == 45 and out[1]["stress_avg"] == 17


def test_the_health_detector_ignores_todays_unfinished_stress():
    from app import health

    rows = [{"date": (TODAY - dt.timedelta(days=n)).isoformat(), "stress_avg": v}
            for n, v in zip(range(30, -1, -1), [25] * 27 + [40, 40, 40, 90])]
    report = health.detect(rows, today=TODAY)
    assert "3 з останніх 6 днів" in report.alerts[0].detail

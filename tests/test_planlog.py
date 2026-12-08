"""Plan-edit logging: the pure formatters + what apply_plan_ops writes to the log."""
import logging
from unittest.mock import patch

from app import planlog
from app.analysis import plans
from app.analysis.service import CallStats, run_plan_generation
from app.garmin import repository
from app.garmin.schemas import GeneratedPlan, PlanOp, PlanWorkout

U1 = 1


def test_describe_op_add_flags_missing_week():
    line = planlog.describe_op(PlanOp(action="add", date="2027-01-04", type="strength",
                                      garmin_template_id=931013083, description="Day 1"))
    assert line.startswith("add 2027-01-04(mon)")
    assert "type=strength" in line and "tpl=931013083" in line
    assert "week=None" in line and '"Day 1"' in line


def test_describe_op_move_and_stored_dict():
    assert planlog.describe_op(
        {"action": "move", "date": "2026-12-31", "to_date": "2027-01-02"}
    ) == "move 2026-12-31(thu) → 2027-01-02(sat)"


def test_describe_op_never_raises_on_garbage():
    assert planlog.describe_op({}) == "? None(?)"


def test_weekday_shape():
    ws = [{"date": "2026-12-08", "type": "easy"}, {"date": "2026-12-15", "type": "easy"},
          {"date": "2026-12-10", "type": "strength"}, {"date": "2026-12-13", "type": "long"}]
    assert planlog.weekday_shape(ws) == "tue=easy×2 thu=strength×1 sun=long×1"


def test_clip():
    assert planlog.clip("a\n  b") == "a b"
    assert planlog.clip("x" * 10, 5) == "xxxx…"


async def _seed_plan(session):
    gen = GeneratedPlan(summary="s", workouts=[
        PlanWorkout(date="2026-07-01", week=1, type="easy", dist_km=4.0, description="d"),
    ])
    with patch.object(plans, "generate_plan_with_stats",
                      return_value=(gen, CallStats(kind="plan", model="m"))):
        return await run_plan_generation(
            session, user_id=U1, goal="first_5k", goal_label="x", target_date=None,
            start_date="2026-06-25", days_per_week=2, intensity="easy", intake={},
            api_key=None)


async def test_apply_logs_each_op_duplicates_and_misses(session, caplog):
    plan = await _seed_plan(session)
    with caplog.at_level(logging.INFO, logger="api"):
        await repository.apply_plan_ops(session, plan, [
            PlanOp(action="add", date="2026-07-01", type="easy", dist_km=3.0),
            PlanOp(action="skip", date="2026-07-09"),
            PlanOp(action="modify", date="2026-07-01", dist_km=5.0),
        ])
    text = caplog.text
    assert "3 op(s)" in text
    assert "add 2026-07-01: easy already planned that day" in text
    assert "no planned session on 2026-07-09" in text
    assert "modify 2026-07-01(wed) dist_km=5.0" in text

"""ST-18 · incomplete-day detection, per-user expected fields, the null-safe merge upsert,
and the build-time "which stored days to refetch" decision. Pure/DB, zero Garmin/LLM."""
import datetime as dt

from app import completeness
from app.garmin import repository, service
from app.garmin.schemas import DailySummary


def _full(date):
    return {"date": date, "sleep_score": 80, "hrv_avg": 55, "stress_avg": 30,
            "bb_charged": 40, "hrv_status": "BALANCED",
            "extra": {"resting_hr": 50, "readiness_score": 70}}


def _sleep_only(date):
    return {"date": date, "sleep_score": 80, "hrv_avg": None, "stress_avg": None,
            "bb_charged": None, "extra": {}}


# ---------- pure completeness ----------

def test_daily_completeness_full_row_is_complete():
    assert completeness.daily_completeness(_full("2026-07-20")) == set()


def test_daily_completeness_missing_fields():
    missing = completeness.daily_completeness(_sleep_only("2026-07-20"))
    assert missing == {"hrv_avg", "stress_avg", "bb_charged", "resting_hr", "readiness_score"}


def test_expected_fields_narrows_to_what_user_has():
    # a user who never produces readiness_score → it's not "expected", so a day missing
    # only that is still complete.
    history = [
        {"date": "2026-07-01", "sleep_score": 80, "hrv_avg": 55, "stress_avg": 30,
         "bb_charged": 40, "extra": {"resting_hr": 50}},   # no readiness ever
    ]
    exp = completeness.expected_fields(history)
    assert "readiness_score" not in exp and "resting_hr" in exp
    row = {"date": "2026-07-02", "sleep_score": 80, "hrv_avg": 55, "stress_avg": 30,
           "bb_charged": 40, "extra": {"resting_hr": 50}}
    assert completeness.daily_completeness(row, exp) == set()


def test_labels_are_ordered_and_ukrainian():
    lbls = completeness.labels({"readiness_score", "hrv_avg"})
    assert lbls == ["HRV", "готовність"]


# ---------- merge upsert (null-safe fill-only) ----------

async def test_upsert_daily_merge_fills_nulls_without_clobbering(session):
    # a recent day (relative to today, so the read_history window always covers it)
    day = dt.date.today().isoformat()
    # store a sleep-only day
    await repository.upsert_daily(session, 1, DailySummary(**_sleep_only(day)))
    await session.commit()

    # a later fetch brings HRV/stress + a real resting_hr but sleep is momentarily None
    fresh = DailySummary(date=day, sleep_score=None, hrv_avg=60, stress_avg=25,
                         bb_charged=None, extra={"resting_hr": 48, "readiness_score": 72})
    await repository.upsert_daily(session, 1, fresh, merge=True)
    await session.commit()

    rows = await repository.read_history(session, 1, days=40)
    row = next(r for r in rows if r["date"] == day)
    assert row["sleep_score"] == 80         # kept (fresh None never clobbers)
    assert row["hrv_avg"] == 60             # filled
    assert row["stress_avg"] == 25          # filled
    assert row["resting_hr"] == 48          # extra filled
    assert (row["extra"] or {}).get("readiness_score") == 72


async def test_upsert_daily_merge_keeps_existing_extra_value(session):
    day = dt.date.today().isoformat()  # relative to today so days=5 window always covers it
    await repository.upsert_daily(session, 2, DailySummary(
        date=day, sleep_score=80, extra={"resting_hr": 50}))
    await session.commit()
    # a fresh fetch reports a DIFFERENT resting_hr — merge must NOT overwrite the stored one
    await repository.upsert_daily(session, 2, DailySummary(
        date=day, extra={"resting_hr": 99, "readiness_score": 70}), merge=True)
    await session.commit()
    rows = await repository.read_history(session, 2, days=5)
    row = next(r for r in rows if r["date"] == day)
    assert row["resting_hr"] == 50   # untouched
    assert (row["extra"] or {}).get("readiness_score") == 70   # new key filled


# ---------- refetch decision ----------

async def test_incomplete_days_to_refetch(session):
    today = dt.date(2026, 7, 22)
    yesterday = (today - dt.timedelta(days=1)).isoformat()
    old = (today - dt.timedelta(days=5)).isoformat()

    # 30-day history: a full day establishes all fields as "expected". That history read is
    # anchored to the `today` passed below, NOT to the process date — otherwise this test
    # would quietly start failing once the real calendar moved 30 days past the fixed dates
    # (it did), and the scan would judge "which fields does this user produce" from a
    # different set of days than the ones it is scanning.
    await repository.upsert_daily(session, 3, DailySummary(**_full(old)))
    # yesterday stored incomplete (sleep only)
    await repository.upsert_daily(session, 3, DailySummary(**_sleep_only(yesterday)))
    await session.commit()

    cached = await repository.read_daily_metrics(session, 3, [yesterday, old])
    result = await service._incomplete_days_to_refetch(session, 3, cached, today)
    assert result == {yesterday}   # incomplete + in window
    # old (5 days) is out of the 2-day window even if incomplete
    assert old not in result


async def test_incomplete_days_complete_day_not_refetched(session):
    today = dt.date(2026, 7, 22)
    yesterday = (today - dt.timedelta(days=1)).isoformat()
    await repository.upsert_daily(session, 4, DailySummary(**_full(yesterday)))
    await session.commit()
    cached = await repository.read_daily_metrics(session, 4, [yesterday])
    assert await service._incomplete_days_to_refetch(session, 4, cached, today) == set()


async def test_read_history_window_is_anchored_to_the_given_day(session):
    """`today` moves the window; the default stays the process date for every other caller."""
    anchor = dt.date(2026, 7, 22)
    await repository.upsert_daily(
        session, 7, DailySummary(**_full((anchor - dt.timedelta(days=3)).isoformat())))
    await session.commit()

    assert await repository.read_history(session, 7, days=30, today=anchor)
    assert await repository.read_history(
        session, 7, days=30, today=anchor + dt.timedelta(days=90)) == []


async def test_a_day_saved_before_it_ended_is_read_once_more(session, monkeypatch):
    """Stored at 8 am and "complete", so its night-only stress stayed as the whole day's."""
    from sqlalchemy import update

    from app.db.models import DailyMetric

    today = dt.date.today()
    yest = today - dt.timedelta(days=1)
    iso, uid = yest.isoformat(), 41
    await repository.upsert_daily(session, uid, DailySummary(
        **{**_full(iso), "stress_avg": 14, "hrv_avg": 45}))
    await session.flush()
    await session.execute(update(DailyMetric).where(DailyMetric.user_id == uid).values(
        updated_at=dt.datetime.combine(yest, dt.time(8)).astimezone(dt.timezone.utc)))
    await session.commit()

    asked = []

    def fetch(dates):
        asked.append([d.isoformat() for d in dates])
        return {d.isoformat(): {**_full(d.isoformat()), "stress_avg": 31, "hrv_avg": None}
                for d in dates}

    monkeypatch.setattr(service, "login", lambda: None)
    monkeypatch.setattr(service, "_fetch_days", fetch)
    monkeypatch.setattr(service, "_activity_rows", lambda n: [])
    monkeypatch.setattr(service, "fetch_planned", lambda n: [])
    for _ in range(2):
        service._recent_payload.clear()
        await service.build_payload_cached(session, uid, days=2, activity_limit=1)

    assert iso in asked[0] and iso not in asked[1]       # once, not on every report
    session.expire_all()
    row = (await repository.read_daily_metrics(session, uid, [iso]))[iso]
    assert row.stress_avg == 31                          # the finished day wins
    assert row.hrv_avg == 45                             # a field that failed to load is kept


async def test_a_day_saved_after_it_ended_is_left_alone(session):
    iso = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    await repository.upsert_daily(session, 42, DailySummary(**_full(iso)))
    await session.commit()
    assert await repository.unfinished_days(session, 42, [iso]) == set()

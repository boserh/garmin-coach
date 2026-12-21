"""Training-plan LLM operations: generation, free-text edits, recovery/weather adaptation
and from-scratch strength sessions.

Everything that produces a structured plan artefact (``GeneratedPlan``/``PlanEdit``/
``StrengthSession``) via Claude, plus the deterministic guards that bound what the model
may do (window + adjust-level + weather-action filters). Split out of the old flat
``analysis.service`` (CODE-01). ``reports`` reuses two small helpers from here
(``_days_to_target``, ``_recent_compliance``) for the weekly digest.
"""
import datetime as dt
import json
import logging
from typing import List, Optional, Tuple

from app import daterel, plankind, planlog, planschedule
from app.analysis.cache import _build_multisport, build_fitness_context
from app.analysis.client import (
    EFFORT_PLAN,
    MODEL_PLAN,
    MODEL_PLAN_GEN,
    NARRATIVE_MAX_TOKENS,
    PLAN_GEN_MAX_TOKENS,
    AnalystError,
    CallStats,
    _complete,
    _run_claude,
)
from app.analysis.prompts import (
    SYSTEM_PLAN,
    SYSTEM_PLAN_ADAPT,
    SYSTEM_PLAN_EDIT,
    SYSTEM_SICK,
    SYSTEM_STRENGTH_GEN,
    SYSTEM_WEATHER_PLAN,
)
from app.core.config import settings
from app.db import away as away_db
from app.db import profile as profile_db
from app.garmin import exercises
from app.garmin.schemas import GeneratedPlan, PlanEdit, StrengthSession

# The `general` goal has no target race — an open-ended, continuously-extended plan.
OPEN_ENDED_GOAL = "general"

# How far back run_plan_edit looks for "recent" sessions to feed the model (see
# _recent_context below) — enough to cover "повтори вчорашнє" / "той самий, що пропустив
# позавчора" without ballooning the context on every edit.
RECENT_EDIT_WINDOW_DAYS = 5

logger = logging.getLogger("claude")


# ---------- TRAINING PLAN GENERATION ----------

def _coerce_plan(text: str) -> GeneratedPlan:
    """Parse Claude's reply into a GeneratedPlan, tolerating ``` fences / surrounding
    prose by slicing to the outermost {...}."""
    s = text.strip()
    i, j = s.find("{"), s.rfind("}")
    if i != -1 and j > i:
        s = s[i:j + 1]
    return GeneratedPlan(**json.loads(s))


def _block_end(start_date: Optional[str], weeks: int) -> Optional[str]:
    """ISO end date (inclusive last day) of an ``weeks``-long block from ``start_date``."""
    try:
        s = dt.date.fromisoformat(start_date or "")
    except (ValueError, TypeError):
        return None
    return (s + dt.timedelta(weeks=weeks) - dt.timedelta(days=1)).isoformat()


_WD_SLUGS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _weeks_span(start: Optional[str], end: Optional[str]) -> int:
    """Inclusive week count covered by ``[start, end]`` — mirrors the numbering
    ``repository.add_strength_workouts`` computes internally, so a generated progression's
    length lines up with how many weekly occurrences actually get placed."""
    try:
        s = dt.date.fromisoformat(start or "")
        e = dt.date.fromisoformat(end or "")
    except (ValueError, TypeError):
        return 1
    if e < s:
        return 1
    return (e - s).days // 7 + 1


def _fill_progression_gaps(sessions: list) -> list:
    """EP-03: forward/back-fill a week-by-week progression's holes (a week whose session
    didn't survive ``_sanitize_strength``) with the nearest valid neighbour, so one bad
    week never leaves a silent gap mid-block. All-``None`` stays all-``None``."""
    filled = list(sessions)
    last = None
    for i, s in enumerate(filled):
        if s is None:
            filled[i] = last
        else:
            last = s
    nxt = None
    for i in range(len(filled) - 1, -1, -1):
        if filled[i] is None:
            filled[i] = nxt
        else:
            nxt = filled[i]
    return filled


def _existing_custom_strength(workouts, intake) -> dict:
    """Weekday slug → an already-generated ``strength_plan`` from the plan's current custom
    strength rows, so an extension reuses them verbatim (no Claude call). Only weekdays the
    intake marks as free-text "custom" are returned."""
    wanted = set(((((intake or {}).get("strength")) or {}).get("custom") or {}).keys())
    if not wanted:
        return {}
    out: dict = {}
    for w in workouts:
        if (w.type or "") != "strength" or not getattr(w, "strength_plan", None):
            continue
        try:
            slug = _WD_SLUGS[dt.date.fromisoformat(w.date).weekday()]
        except (ValueError, TypeError):
            continue
        if slug in wanted and slug not in out:
            out[slug] = w.strength_plan
    return out


async def _recent_lifts(session, user_id: int, weeks: int = 4) -> dict:
    """NF-27: ``{exercise: {top_weight_kg, typical_reps, e1rm, sessions}}`` over the last
    ``weeks``. Empty for someone with no logged strength sets, in which case the prompt
    simply doesn't get the field and behaves exactly as before."""
    from app import strengthstats
    from app.garmin import repository

    rows = await repository.strength_sessions(session, user_id, weeks=weeks + 2)
    return strengthstats.recent_lifts(rows, weeks=weeks) if rows else {}


async def _add_plan_strength(
    session, plan, *, intake, fitness, api_key, model,
    start: Optional[str] = None, end: Optional[str] = None,
    week_offset: int = 0, reuse_only: bool = False,
) -> int:
    """Lay the plan's opt-in strength sessions on their weekdays (best-effort — never fails
    plan creation). Two sources: saved Garmin Day 1/Day 2 workouts (snapshotted here, cloned
    on push) and free-text "інше…" sessions built from scratch. ``start``/``end`` bound the
    window (an extension passes the new block); ``week_offset`` continues week numbering.
    Confirmed setup-form previews (``custom_generated``) are reused verbatim, skipping the
    Claude call — and, since a preview is inherently a single approved session, that
    weekday stays the pre-EP-03 "same session every week" shape rather than progressing
    (the user previewed exactly that session, nothing else). With ``reuse_only`` a
    free-text weekday with no reusable session is skipped rather than regenerated (used by
    extensions, which reuse the first block's sessions). Otherwise (fresh generation, no
    confirmed preview), EP-03: a free-text weekday's session PROGRESSES week to week —
    ``generate_strength_progression_with_stats`` returns one session per week (weight/reps
    growth + a deload every 4th week) when the window spans more than one week."""
    from app.garmin import repository

    strength = (intake or {}).get("strength") or {}
    assignments = strength.get("assignments") or {}
    custom = strength.get("custom") or {}
    custom_generated = strength.get("custom_generated") or {}
    if not (strength.get("enabled") and (assignments or custom)):
        return 0
    weeks_span = _weeks_span(start or plan.start_date, end or plan.target_date)
    try:
        from fastapi.concurrency import run_in_threadpool

        from app.garmin import client, workout_export
        amap: dict = {}
        snapshots: dict = {}
        if assignments:
            workouts = await run_in_threadpool(client.fetch_workouts)
            if not workouts:
                logger.warning(f"PLAN strength snapshot empty: fetch_workouts() plan={plan.id}")
            saved = {w["id"]: workout_export.clean_workout_name(w["name"]) for w in workouts}
            amap = {slug: {"id": wid, "name": saved.get(wid) or "Силова"}
                    for slug, wid in assignments.items()}
            # Snapshot each chosen template's exercises + name NOW (Garmin is bound here),
            # so /plan renders the accordion from the DB instead of re-fetching per load.
            for tid in set(assignments.values()):
                raw = await run_in_threadpool(client.fetch_workout_full, tid)
                if raw:
                    snapshots[tid] = {
                        "name": (raw.get("workoutName") or "").strip() or None,
                        "exercises": workout_export.read_exercises(raw),
                        "blocks": workout_export.read_blocks(raw),  # supersets/sets/rest
                    }
                else:
                    logger.warning(f"PLAN strength snapshot empty tid={tid} plan={plan.id}")
        # NF-27: the executed sets from the last few weeks (zero Garmin/LLM cost — they're
        # already stored) so the generated progression starts from the achieved weight.
        recent_lifts = await _recent_lifts(session, plan.user_id)
        # Generate each distinct free-text session once, sanitise categories, and lay it on
        # its weekday as a from-scratch strength_plan (built natively on push).
        custom_plans: dict = {}
        gen_cache: dict = {}
        for slug, desc in custom.items():
            key = (desc or "").strip().lower()
            if not key:
                continue
            # A confirmed preview / reused session for this weekday → skip the Claude call.
            pre = repository._sanitize_strength(custom_generated.get(slug)) \
                if custom_generated.get(slug) else None
            if pre:
                custom_plans[slug] = pre
                continue
            if reuse_only:
                continue   # extension with nothing to reuse — skip rather than pay
            if key not in gen_cache:
                try:
                    if weeks_span > 1:
                        sessions, _ = await _run_claude(
                            generate_strength_progression_with_stats,
                            {"description": desc, "fitness": fitness or None,
                             "exercise_categories": exercises.CATEGORIES,
                             "weeks": weeks_span,
                             # NF-27: what was ACTUALLY lifted recently. Without this the
                             # progression planned next block's weights out of the model's
                             # head and never checked them against reality — an open loop
                             # that is the whole reason this ticket exists.
                             "recent_lifts": recent_lifts or None},
                            api_key, model,
                            session=session, user_id=plan.user_id)
                        progression = _fill_progression_gaps(
                            [repository._sanitize_strength(s) for s in sessions])
                        gen_cache[key] = progression if any(progression) else None
                    else:
                        sess, _ = await _run_claude(
                            generate_strength_with_stats,
                            {"description": desc, "fitness": fitness or None,
                             "exercise_categories": exercises.CATEGORIES},
                            api_key, model,
                            session=session, user_id=plan.user_id)
                        gen_cache[key] = repository._sanitize_strength(sess)
                except Exception:
                    logger.exception(f"PLAN strength gen failed plan={plan.id}")
                    gen_cache[key] = None
            if gen_cache[key]:
                custom_plans[slug] = gen_cache[key]
        n = await repository.add_strength_workouts(
            session, plan, amap, snapshots, custom_plans,
            start=start, end=end, week_offset=week_offset)
        logger.info(f"PLAN strength plan={plan.id}: +{n} sessions "
                    f"({len(amap)} saved, {len(custom_plans)} custom)")
        placed = [f"{slug}={t['name']}(tpl={t['id']})" for slug, t in amap.items()]
        placed += [f"{slug}=custom" for slug in custom_plans]
        logger.info(f"PLAN strength plan={plan.id} days: {' '.join(placed) or '-'} "
                    f"window={start or plan.start_date}..{end or plan.target_date}")
        return n
    except Exception:
        logger.exception(f"PLAN strength add failed plan={plan.id}")
        return 0


def generate_plan_with_stats(
    context: dict, api_key: Optional[str] = None, model: Optional[str] = None,
    on_text=None,
) -> Tuple[GeneratedPlan, CallStats]:
    """Generate a structured training plan. Returns (GeneratedPlan, stats); one retry
    with a stricter JSON nudge before giving up. Raises AnalystError on API/parse failure.
    Not dedup-cached — dates are relative to today, so every generation is fresh.
    ``model`` picks the engine (Opus default, Fable via the form toggle). ``on_text``
    streams the raw reply (``_session_counter`` turns it into a progress line)."""
    model = model or MODEL_PLAN_GEN
    text, stats = _complete(model, SYSTEM_PLAN, context, "plan", api_key,
                            max_tokens=PLAN_GEN_MAX_TOKENS, effort=EFFORT_PLAN,
                            on_text=on_text)
    try:
        return _coerce_plan(text), stats
    except Exception:
        retry = dict(context, _note="Поверни ЛИШЕ валідний JSON за схемою, без тексту навколо.")
        text, stats2 = _complete(model, SYSTEM_PLAN, retry, "plan", api_key,
                                 max_tokens=PLAN_GEN_MAX_TOKENS, effort=EFFORT_PLAN,
                                 on_text=on_text)
        stats.input_tokens += stats2.input_tokens
        stats.output_tokens += stats2.output_tokens
        stats.cost_usd += stats2.cost_usd
        try:
            return _coerce_plan(text), stats
        except Exception as e:
            logger.error(f"PLAN parse failed: {e}")
            raise AnalystError(
                "Не вдалось згенерувати план (некоректна відповідь). Спробуй ще раз."
            )


def generate_strength_with_stats(
    context: dict, api_key: Optional[str] = None, model: Optional[str] = None
) -> Tuple[StrengthSession, CallStats]:
    """Generate ONE from-scratch strength session from a free-text description (the setup
    form's "інше…" option). Returns (StrengthSession, stats); one retry on a parse miss.
    Raises AnalystError on failure. Categories are validated later by _sanitize_strength."""
    model = model or MODEL_PLAN_GEN

    def _parse(t: str) -> StrengthSession:
        s = t.strip()
        i, j = s.find("{"), s.rfind("}")
        if i != -1 and j != -1:
            s = s[i:j + 1]
        return StrengthSession(**json.loads(s))

    text, stats = _complete(model, SYSTEM_STRENGTH_GEN, context, "plan", api_key,
                            max_tokens=NARRATIVE_MAX_TOKENS)
    try:
        return _parse(text), stats
    except Exception:
        retry = dict(context, _note="Поверни ЛИШЕ валідний JSON сесії за схемою.")
        text, st2 = _complete(model, SYSTEM_STRENGTH_GEN, retry, "plan", api_key,
                            max_tokens=NARRATIVE_MAX_TOKENS)
        stats.input_tokens += st2.input_tokens
        stats.output_tokens += st2.output_tokens
        stats.cost_usd += st2.cost_usd
        try:
            return _parse(text), stats
        except Exception as e:
            logger.error(f"STRENGTH gen parse failed: {e}")
            raise AnalystError("Не вдалось згенерувати силову з опису. Спробуй інакше.")


def generate_strength_progression_with_stats(
    context: dict, api_key: Optional[str] = None, model: Optional[str] = None,
) -> Tuple[List[StrengthSession], CallStats]:
    """EP-03: generate a WEEK-BY-WEEK progression of strength sessions from a free-text
    description — ``context["weeks"]`` sets how many (weight/reps growth, deload every
    4th week; see SYSTEM_STRENGTH_GEN). Returns (one StrengthSession per week, stats).

    Degrades gracefully rather than erroring: a reply with fewer sessions than ``weeks``
    (or the old single-session shape, if the model ignores the array format) is padded by
    repeating the last/only session — the pre-EP-03 "same session every week" behaviour,
    never a failed generation. Raises AnalystError only when nothing parses at all."""
    model = model or MODEL_PLAN_GEN
    weeks = max(1, int(context.get("weeks") or 1))

    def _parse(t: str) -> List[StrengthSession]:
        s = t.strip()
        i, j = s.find("{"), s.rfind("}")
        if i != -1 and j != -1:
            s = s[i:j + 1]
        data = json.loads(s)
        if isinstance(data, dict) and isinstance(data.get("weeks"), list) and data["weeks"]:
            sessions = [StrengthSession(**w) for w in data["weeks"]]
        else:
            sessions = [StrengthSession(**data)]  # model returned one session — replicate it
        if len(sessions) < weeks:
            sessions = sessions + [sessions[-1]] * (weeks - len(sessions))
        return sessions[:weeks]

    # Progression responses are N sessions long — give it real room (same ceiling as the
    # main plan generation, an equally infrequent Opus-affordable call).
    text, stats = _complete(model, SYSTEM_STRENGTH_GEN, context, "plan", api_key,
                            max_tokens=PLAN_GEN_MAX_TOKENS, effort=EFFORT_PLAN)
    try:
        return _parse(text), stats
    except Exception:
        retry = dict(context, _note=(
            "Поверни ЛИШЕ валідний JSON за схемою — масив weeks довжиною "
            f"{weeks}, якщо weeks>1 у вхідних даних."))
        text, st2 = _complete(model, SYSTEM_STRENGTH_GEN, retry, "plan", api_key,
                              max_tokens=PLAN_GEN_MAX_TOKENS, effort=EFFORT_PLAN)
        stats.input_tokens += st2.input_tokens
        stats.output_tokens += st2.output_tokens
        stats.cost_usd += st2.cost_usd
        try:
            return _parse(text), stats
        except Exception as e:
            logger.error(f"STRENGTH progression gen parse failed: {e}")
            raise AnalystError("Не вдалось згенерувати прогресію силової з опису. Спробуй інакше.")


def _session_counter(progress):
    """An ``on_text`` for plan generation: the reply is JSON nobody wants to read as it
    streams, but how many sessions it holds so far is exactly the progress a waiting page
    should show. Counts ``"date"`` keys across chunk boundaries (a 5-char tail is kept,
    one shorter than the key, so nothing is counted twice). Runs on the Claude worker
    thread; ``progress`` must be thread-safe (``livejobs.Job.emit_threadsafe``)."""
    state = {"n": 0, "tail": ""}

    def on_text(chunk: str) -> None:
        buf = state["tail"] + chunk
        found = buf.count('"date"')
        state["tail"] = buf[-5:]
        if found:
            state["n"] += found
            progress("status", {"text": f"складаю план: {state['n']} тренувань…"})
    return on_text


def _gen_args(progress) -> tuple:
    """``_run_claude``'s extra argument for a watched generation — none otherwise, so a
    ``generate_plan_with_stats`` stand-in with the old three-argument shape still fits."""
    return (_session_counter(progress),) if progress else ()


async def run_plan_generation(
    session, *, user_id: int, goal: str, goal_label: Optional[str],
    target_date: Optional[str], start_date: Optional[str], days_per_week: Optional[int],
    intensity: Optional[str], intake: Optional[dict], api_key: Optional[str] = None,
    run_days: Optional[list] = None, long_run_day: Optional[str] = None,
    model: Optional[str] = None, progress=None,
):
    """Build context, generate the plan, persist it (archiving any active plan), log a
    ReportLog(kind="plan"), and return the new TrainingPlan. ``model`` selects the
    generation engine (Opus default; Fable via the setup-form toggle). ``progress(name,
    data)`` (a live waiting page) gets status lines as it goes."""
    gen_model = model or MODEL_PLAN_GEN
    from app.garmin import repository

    # The `general` goal is open-ended: never pin the plan to a race date; instead plan a
    # first block of PLAN_BLOCK_WEEKS weeks (the daily job auto-extends it later). The model
    # gets a concrete block-end as its range + an open_ended flag (no taper) — see SYSTEM_PLAN.
    open_ended = goal == OPEN_ENDED_GOAL
    ctx_target = target_date
    strength_end = target_date
    if open_ended:
        target_date = None
        ctx_target = _block_end(start_date, settings.PLAN_BLOCK_WEEKS)
        strength_end = ctx_target

    recent_runs = [a for a in await repository.list_activities(session, user_id, n=10)
                   if "run" in (a.get("type") or "")]
    recovery = await repository.read_history(session, user_id, days=30)
    weekly_volume = await repository.weekly_run_volume(session, user_id, weeks=8)
    fitness = await build_fitness_context(session, user_id)
    multisport = await _build_multisport(session, user_id)
    context = {
        "today": dt.date.today().isoformat(),
        "goal": goal, "start_date": start_date, "target_date": ctx_target,
        "open_ended": open_ended,
        "days_per_week": days_per_week, "intensity": intensity,
        "run_days": run_days, "long_run_day": long_run_day, "intake": intake,
        "recent_runs": recent_runs, "recovery": recovery[-14:],
        "weekly_volume": weekly_volume or None,
        "fitness": fitness or None,
        "multisport": multisport,
        "season": (intake or {}).get("season") or None,
        "cycling": (intake or {}).get("cycling") or None,
        # NF-17: a race target time (seconds) — SYSTEM_PLAN derives target paces from it
        # when it's realistic for the fitness snapshot, else says so honestly in the summary.
        "target_time_s": (intake or {}).get("target_time_s") or None,
        # EP-18: a year of "what actually works on this athlete" beats a generic template —
        # this is the whole point of keeping a profile at all.
        "athlete_profile": await profile_db.build_context(session, user_id),
        # NF-34: a trip already on the calendar. A plan built as if those weeks were normal
        # training weeks is wrong the day it is generated.
        "away": await away_db.build_context(session, user_id),
    }
    strength_intake = (intake or {}).get("strength") or {}
    strength_days = (sorted({**(strength_intake.get("assignments") or {}),
                             **(strength_intake.get("custom") or {})})
                     if strength_intake.get("enabled") else "off")
    logger.info(f"PLAN generating user={user_id} goal={goal} model={gen_model} "
                f"start={start_date} target={ctx_target} days/week={days_per_week} "
                f"run_days={run_days} long={long_run_day} intensity={intensity} "
                f"strength={strength_days} "
                f"away={len(context['away'] or [])} ({len(recent_runs)} recent runs)")
    if progress:
        progress("status", {"text": "складаю план…"})
    try:
        plan_out, stats = await _run_claude(
            generate_plan_with_stats, context, api_key, gen_model, *_gen_args(progress),
            session=session, user_id=user_id)
    except AnalystError as e:
        await repository.log_report(
            session, user_id=user_id, kind="plan", model=gen_model, ok=False,
            question=goal, error=str(e)[:512],
        )
        raise
    logger.info(f"PLAN parsed user={user_id}: {len(plan_out.workouts)} workouts")
    logger.info(f"PLAN shape user={user_id}: {planlog.weekday_shape(plan_out.workouts)}")
    plan = await repository.create_plan(
        session, user_id, goal=goal, goal_label=goal_label, target_date=target_date,
        start_date=start_date, days_per_week=days_per_week, intensity=intensity,
        intake=intake, summary=plan_out.summary, workouts=plan_out.workouts,
    )
    if progress and (intake or {}).get("strength"):
        progress("status", {"text": "додаю силові…"})
    await _add_plan_strength(
        session, plan, intake=intake, fitness=fitness, api_key=api_key, model=gen_model,
        end=strength_end,
    )
    await repository.log_report(
        session, user_id=user_id, kind=stats.kind, model=stats.model,
        input_tokens=stats.input_tokens, output_tokens=stats.output_tokens,
        cost_usd=stats.cost_usd, ok=True, cached=stats.cached,
        question=f"plan: {goal}", report_text=plan_out.summary,
    )
    return plan


async def run_plan_extension(
    session, *, user_id: int, api_key: Optional[str] = None,
    model: Optional[str] = None, weeks: Optional[int] = None,
):
    """Append the next block to an open-ended (``general``) plan, continuing progression
    from where it currently ends — the rolling top-up behind the daily auto-extend job.
    Returns the plan (now longer) or ``None`` when there's no active open-ended plan.
    Appends ``PlannedWorkout`` rows to the SAME plan (never archives) and logs a
    ReportLog(kind="plan"). Best-effort strength: reuses the first block's custom sessions
    and re-clones saved templates onto the new weeks (no extra Claude call)."""
    from app.garmin import repository

    gen_model = model or MODEL_PLAN_GEN
    weeks = weeks or settings.PLAN_BLOCK_WEEKS
    plan = await repository.get_active_plan(session, user_id)
    if plan is None or plan.target_date or plan.goal != OPEN_ENDED_GOAL:
        return None   # only open-ended plans extend

    last = await repository.last_workout_date(session, plan.id)
    anchor = dt.date.today()
    if last:
        try:
            anchor = max(anchor, dt.date.fromisoformat(last))
        except ValueError:
            pass
    new_start = (anchor + dt.timedelta(days=1)).isoformat()
    block_end = _block_end(new_start, weeks)

    intake = plan.intake or {}
    existing = await repository.list_workouts(session, plan.id)
    # The tail of the existing plan so the model continues progression, not restarts.
    # ``work_pace`` so a pace target re-set by calibration (or by hand) is where the next
    # block starts from — without it "continue the paces" had no paces to continue.
    from app import stepmatch
    tail = [{"date": w.date, "type": w.type, "dist_km": w.dist_km,
             **({"work_pace": wp} if (wp := stepmatch.work_pace(w.steps)) else {})}
            for w in existing[-18:]]
    week_offset = max((w.week or 0) for w in existing) if existing else 0

    recent_runs = [a for a in await repository.list_activities(session, user_id, n=10)
                   if "run" in (a.get("type") or "")]
    recovery = await repository.read_history(session, user_id, days=30)
    weekly_volume = await repository.weekly_run_volume(session, user_id, weeks=8)
    fitness = await build_fitness_context(session, user_id)
    multisport = await _build_multisport(session, user_id)
    context = {
        "today": dt.date.today().isoformat(),
        "goal": plan.goal, "start_date": new_start, "target_date": block_end,
        "open_ended": True, "extension": True, "previous_weeks": tail,
        "days_per_week": plan.days_per_week, "intensity": plan.intensity,
        "run_days": intake.get("run_days"), "long_run_day": intake.get("long_run_day"),
        "intake": intake,
        "recent_runs": recent_runs, "recovery": recovery[-14:],
        "weekly_volume": weekly_volume or None,
        "fitness": fitness or None, "multisport": multisport,
        "season": intake.get("season") or None,
        "cycling": intake.get("cycling") or None,
        "target_time_s": intake.get("target_time_s") or None,   # NF-17 (open-ended: normally None)
    }
    logger.info(f"PLAN extend user={user_id} plan={plan.id} {new_start}..{block_end}")
    try:
        plan_out, stats = await _run_claude(
            generate_plan_with_stats, context, api_key, gen_model,
            session=session, user_id=user_id)
    except AnalystError as e:
        await repository.log_report(
            session, user_id=user_id, kind="plan", model=gen_model, ok=False,
            question=f"extend: {plan.goal}", error=str(e)[:512],
        )
        raise
    added = await repository.append_workouts(
        session, plan, plan_out.workouts, week_offset=week_offset)
    logger.info(f"PLAN extend user={user_id} plan={plan.id}: +{added} workouts")

    # Extend opt-in strength onto the new block, reusing the first block's custom sessions
    # (no extra Claude call); saved-template picks are re-cloned cheaply.
    reuse = _existing_custom_strength(existing, intake)
    if reuse:
        strength = dict(intake.get("strength") or {}, custom_generated=reuse)
        intake = dict(intake, strength=strength)
    await _add_plan_strength(
        session, plan, intake=intake, fitness=fitness, api_key=api_key, model=gen_model,
        start=new_start, end=block_end, week_offset=week_offset, reuse_only=True,
    )
    await repository.log_report(
        session, user_id=user_id, kind=stats.kind, model=stats.model,
        input_tokens=stats.input_tokens, output_tokens=stats.output_tokens,
        cost_usd=stats.cost_usd, ok=True, cached=stats.cached,
        question=f"extend: {plan.goal}", report_text=plan_out.summary,
    )
    return plan


# ---------- SCHEDULE REBUILD ----------

# What a rebuild's confirmation quotes as its price ceiling: the generation's full
# max_tokens output plus a typical context. A ceiling, not a guess at the bill — the
# confirmation sits BEFORE the call precisely because a ❌ after it would be money spent.
REBUILD_INPUT_TOKENS_TYPICAL = 20000


def rebuild_cost_ceiling_usd(model: Optional[str] = None) -> float:
    from app.analysis.client import PRICES

    pin, pout = PRICES.get(model or MODEL_PLAN_GEN, (0.0, 0.0))
    return (REBUILD_INPUT_TOKENS_TYPICAL * pin + PLAN_GEN_MAX_TOKENS * pout) / 1_000_000


def _rebuild_window(plan, last_date: Optional[str], today: dt.date) -> Tuple[str, str]:
    """``(start, end)`` ISO of the part of the plan a rebuild regenerates: from tomorrow
    (today's session stays — the athlete may be about to run it) to the race date, or, for
    an open-ended plan, to where it currently reaches — at least a full block when it is
    about to run out anyway. Raises ``AnalystError`` when a race plan has nothing left."""
    start = today + dt.timedelta(days=1)
    if plan.target_date:
        end = plan.target_date
        if end < start.isoformat():
            raise AnalystError("Програма вже закінчилась — перебудовувати нічого.")
        return start.isoformat(), end
    if last_date and last_date >= (start + dt.timedelta(days=6)).isoformat():
        return start.isoformat(), last_date
    return start.isoformat(), _block_end(start.isoformat(), settings.PLAN_BLOCK_WEEKS)


def schedule_proposal(plan, proposed) -> Optional[dict]:
    """The pending-state form of a model-proposed schedule change, or None when there is
    none to make (no ``schedule``, or the same one the plan already has).

    ``{run_days, long_run_day, strength_days, lines, start, cost_usd}`` — normalised
    (``app.planschedule``) so what the confirmation SHOWS is exactly what ✅ applies, with
    the old → new lines, the date the rebuild starts from and the price ceiling the user is
    agreeing to. Raises ``AnalystError`` with a user-facing reason for a schedule that
    can't be applied."""
    if proposed is None:
        return None
    cur = planschedule.current(plan)
    try:
        new = planschedule.normalize(proposed, cur)
    except planschedule.ScheduleError as e:
        raise AnalystError(str(e))
    if not planschedule.is_change(new, cur):
        return None
    start = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    if plan.target_date and plan.target_date < start:
        raise AnalystError("Програма вже закінчилась — перебудовувати нічого.")
    return dict(new, lines=planschedule.describe(new, cur), start=start,
                cost_usd=round(rebuild_cost_ceiling_usd(), 2))


def _strength_source(rows, slug: str, start: str):
    """The session a strength weekday carries forward into a rebuild: its next upcoming
    occurrence (so a progression continues from where it is), else its latest one."""
    on_day = [w for w in rows if plankind.is_strength(w.type)
              and (w.garmin_template_id or w.strength_plan)
              and _WD_SLUGS[dt.date.fromisoformat(w.date).weekday()] == slug]
    upcoming = [w for w in on_day if w.date >= start]
    return (upcoming or on_day[-1:] or [None])[0]


def _relaid_strength(rows, mapping: dict, *, start: str) -> tuple:
    """``(assignments, snapshots, custom)`` for ``repository.add_strength_workouts`` that
    lay the plan's EXISTING strength sessions onto their new weekdays — ``mapping`` is
    ``planschedule.remap``'s ``{new day: old day}``. Built from the rows already in the plan
    (template id + snapshot, or the generated ``strength_plan``), so it costs no Claude call
    and no Garmin request: a Garmin outage cannot silently drop the strength half of a
    rebuild. Read BEFORE the old tail is deleted — those rows are the source."""
    amap, snapshots, custom = {}, {}, {}
    for new_day, old_day in mapping.items():
        src = _strength_source(rows, old_day, start)
        if src is None:
            continue
        if src.strength_plan:
            custom[new_day] = src.strength_plan
        else:
            amap[new_day] = {"id": src.garmin_template_id,
                             "name": src.description or "Силова"}
            if src.strength_snapshot:
                snapshots[src.garmin_template_id] = src.strength_snapshot
    return amap, snapshots, custom


async def run_plan_rebuild(
    session, *, user_id: int, schedule: dict, api_key: Optional[str] = None,
    model: Optional[str] = None, progress=None,
) -> dict:
    """Regenerate the rest of the active plan under a new weekly schedule — the ✅ of a
    chat-proposed schedule change («3 пробіжки на тиждень замість 2»).

    Not a new plan: the plan row, its history (every session up to today, done or missed)
    and its goal stay; only the planned tail from tomorrow is replaced. The model gets
    that history as ``previous_weeks`` (WITH statuses) and continues from where the athlete
    actually is, but lays the remaining weeks out from scratch for the new days — a third
    run changes every week's volume split and key-session spacing, which is why this isn't
    an ``add`` per week. The schedule is then written onto the plan (``days_per_week``,
    ``intake.run_days``/``long_run_day``, the strength weekdays), where the open-ended
    auto-extension and /ask read it.

    Order is chosen so that a failure costs as little as possible: the Garmin check comes
    before the (Opus) call, the call before anything is deleted, and the swap itself is one
    commit. Pushed sessions of the old tail are taken off the calendar here (a deleted row
    is invisible to the sync's cleanup); pushing the new window is the caller's
    ``plan_sync.sync_plan_to_garmin``, as after a generation. Requires a bound user
    provider when any of the old tail is on the calendar.

    ``progress(name, data)`` (a live waiting page) gets status lines as it goes.

    Returns ``{plan, added, removed, summary, start, end}``."""
    from fastapi.concurrency import run_in_threadpool

    from app.garmin import plan_sync, repository
    from app.garmin.providers import get_provider

    gen_model = model or MODEL_PLAN_GEN
    plan = await repository.get_active_plan(session, user_id)
    if plan is None:
        raise AnalystError("Немає активної програми. Створи її на сторінці /plan у вебі.")
    cur = planschedule.current(plan)
    try:
        new = planschedule.normalize(schedule, cur)
    except planschedule.ScheduleError as e:
        raise AnalystError(str(e))

    today = dt.date.today()
    today_s = today.isoformat()
    rows = await repository.list_workouts(session, plan.id)
    start, end = _rebuild_window(
        plan, await repository.last_workout_date(session, plan.id), today)
    replace_strength = new["strength_days"] is not None
    drop = [w for w in rows
            if w.date >= start and w.status == "planned" and w.completed_activity_id is None
            and (replace_strength or not plankind.is_strength(w.type))]
    pushed = [w for w in drop if w.garmin_workout_id is not None]
    if pushed:
        # Checked before the paid call: rows that are on the watch can't be deleted
        # without taking them off it first, and a rebuild that can't is better refused
        # now than paid for and then left half-applied.
        try:
            await run_in_threadpool(get_provider().login)
        except Exception as e:
            logger.warning(f"PLAN rebuild user={user_id}: Garmin unavailable ({e!r})")
            raise AnalystError(
                "Garmin зараз недоступний, а частина тренувань уже на годиннику — їх треба "
                "прибрати перед перебудовою. Спробуй трохи пізніше; план без змін.")

    intake = dict(plan.intake or {}, run_days=new["run_days"],
                  long_run_day=new["long_run_day"])
    if replace_strength:
        intake["strength"] = planschedule.remap_strength_intake(
            intake.get("strength") or {}, new["strength_days"])
    from app import stepmatch
    history = [{"date": w.date, "type": w.type, "dist_km": w.dist_km, "status": w.status,
                **({"work_pace": wp} if (wp := stepmatch.work_pace(w.steps)) else {})}
               for w in rows if w.date <= today_s and not plankind.is_strength(w.type)][-18:]

    recent_runs = [a for a in await repository.list_activities(session, user_id, n=10)
                   if "run" in (a.get("type") or "")]
    recovery = await repository.read_history(session, user_id, days=30)
    weekly_volume = await repository.weekly_run_volume(session, user_id, weeks=8)
    fitness = await build_fitness_context(session, user_id)
    multisport = await _build_multisport(session, user_id)
    context = {
        "today": today_s,
        "goal": plan.goal, "start_date": start, "target_date": end,
        "open_ended": not plan.target_date, "rebuild": True, "previous_weeks": history,
        "days_per_week": len(new["run_days"]), "intensity": plan.intensity,
        "run_days": new["run_days"], "long_run_day": new["long_run_day"],
        "intake": intake,
        "recent_runs": recent_runs, "recovery": recovery[-14:],
        "weekly_volume": weekly_volume or None,
        "fitness": fitness or None, "multisport": multisport,
        "season": intake.get("season") or None,
        "cycling": intake.get("cycling") or None,
        "target_time_s": intake.get("target_time_s") or None,
        "athlete_profile": await profile_db.build_context(session, user_id),
        "away": await away_db.build_context(session, user_id),
    }
    question = f"rebuild: {planschedule.day_list(new['run_days'])}"
    logger.info(f"PLAN rebuild user={user_id} plan={plan.id} {start}..{end} "
                f"run_days={new['run_days']} strength_days={new['strength_days']}")
    if progress:
        progress("status", {"text": "перебудовую план…"})
    try:
        plan_out, stats = await _run_claude(
            generate_plan_with_stats, context, api_key, gen_model, *_gen_args(progress),
            session=session, user_id=user_id)
    except AnalystError as e:
        await repository.log_report(
            session, user_id=user_id, kind="plan", model=gen_model, ok=False,
            question=question, error=str(e)[:512],
        )
        raise
    # Strength is laid separately (below, or left as it was) — never from the generator,
    # which is told so; and nothing outside the window this rebuild owns.
    fresh = [w for w in plan_out.workouts
             if start <= w.date <= end and not plankind.is_strength(w.type)]
    await repository.log_report(
        session, user_id=user_id, kind=stats.kind, model=stats.model,
        input_tokens=stats.input_tokens, output_tokens=stats.output_tokens,
        cost_usd=stats.cost_usd, ok=bool(fresh), cached=stats.cached,
        question=question, report_text=plan_out.summary,
        **({} if fresh else {"error": "rebuild: no sessions in the window"}),
    )
    if not fresh:
        raise AnalystError("Не вдалось перебудувати план (порожня відповідь). План без змін.")

    relaid = (_relaid_strength(
        rows, planschedule.remap(cur["strength_days"], new["strength_days"]), start=start)
        if replace_strength else ({}, {}, {}))
    for w in pushed:
        await plan_sync.remove_workout(session, w)
    added = await repository.replace_future_workouts(session, plan, drop, fresh)
    if any(relaid):
        added += await repository.add_strength_workouts(
            session, plan, *relaid, start=start, end=end)
    await repository.renumber_weeks(session, plan, start)
    plan.days_per_week = len(new["run_days"])
    plan.intake = intake   # reassign (not mutate) so SQLAlchemy sees the JSON change
    if plan_out.summary:
        plan.summary = plan_out.summary
    await session.commit()
    logger.info(f"PLAN rebuild user={user_id} plan={plan.id}: -{len(drop)} +{added}")
    return {"plan": plan, "added": added, "removed": len(drop),
            "summary": plan_out.summary, "start": start, "end": end}


async def run_strength_preview(
    session, *, user_id: int, description: str, api_key: Optional[str] = None,
    model: Optional[str] = None,
) -> Optional[dict]:
    """Generate + sanitise ONE from-scratch strength session for the setup form's
    "Прев'ю" button (ST-05) — the same context/model as plan generation, so a confirmed
    preview matches what generation would have produced. Logs a ReportLog(kind="strength")
    so the (paid) call is visible in cost tracking. Returns the stored ``strength_plan``
    dict ({name, warmup_s, blocks}) or None if nothing valid remained after sanitising.
    Not dedup-cached (like the other plan-gen calls)."""
    gen_model = model or MODEL_PLAN_GEN
    from app.garmin import repository

    fitness = await build_fitness_context(session, user_id)
    context = {"description": description, "fitness": fitness or None,
               "exercise_categories": exercises.CATEGORIES}
    try:
        sess, stats = await _run_claude(
            generate_strength_with_stats, context, api_key, gen_model,
            session=session, user_id=user_id)
    except AnalystError as e:
        await repository.log_report(
            session, user_id=user_id, kind="strength", model=gen_model, ok=False,
            question=f"strength: {description[:120]}", error=str(e)[:512],
        )
        raise
    await repository.log_report(
        session, user_id=user_id, kind="strength", model=stats.model,
        input_tokens=stats.input_tokens, output_tokens=stats.output_tokens,
        cost_usd=stats.cost_usd, ok=True, cached=stats.cached,
        question=f"strength: {description[:120]}",
    )
    return repository._sanitize_strength(sess)


def _coerce_edit(text: str) -> PlanEdit:
    s = text.strip()
    i, j = s.find("{"), s.rfind("}")
    if i != -1 and j > i:
        s = s[i:j + 1]
    return PlanEdit(**json.loads(s))


# Output budget for plan_edit / plan_adapt. A pace re-target across every upcoming
# session is one `modify` op with full `steps` per session (plus, when `risky`, a
# second `alt_operations` set) — mostly Ukrainian text, which tokenises densely. The old
# flat 1500 cut such a reply off mid-JSON, and the retry, given the same budget, was cut
# off at the same place: "Не вдалось зрозуміти зміну" for a perfectly clear request.
PLAN_OPS_MAX_TOKENS = 4000
# A reply that still hit the budget gets one retry with this much room.
PLAN_OPS_RETRY_MAX_TOKENS = 8000


def _plan_ops_with_stats(
    context: dict, api_key: Optional[str], *,
    system: str, kind: str, log_label: str, error_msg: str,
) -> Tuple[PlanEdit, CallStats]:
    """Shared engine for the AST-identical plan_edit / plan_adapt calls (CODE-06):
    build the message, call Claude, parse into a ``PlanEdit`` with one retry, else
    ``AnalystError``. Callers differ only in system prompt, ReportLog ``kind``, the
    ``claude`` log label and the user-facing error. Deliberately un-cached (adaptation
    must not be dedup-cached — see CODE-06).

    A parse miss on a reply that ended on ``max_tokens`` is a truncation, not malformed
    JSON — so the retry gets a bigger budget instead of the same one (which would just
    truncate again in the same place)."""
    model = MODEL_PLAN
    text, stats = _complete(model, system, context, kind, api_key,
                            max_tokens=PLAN_OPS_MAX_TOKENS)
    try:
        return _coerce_edit(text), stats
    except Exception as e:
        truncated = stats.stop_reason == "max_tokens"
        logger.warning(f"{log_label} parse miss (stop={stats.stop_reason}), retrying: {e}")
        if truncated:
            note = ("Попередня відповідь не вмістилась і обірвалась. Поверни ЛИШЕ валідний "
                    "JSON за схемою, максимально стисло: короткі description, без зайвих полів.")
            budget = PLAN_OPS_RETRY_MAX_TOKENS
        else:
            note = "Поверни ЛИШЕ валідний JSON за схемою, без тексту навколо."
            budget = PLAN_OPS_MAX_TOKENS
        retry = dict(context, _note=note)
        text, stats2 = _complete(model, system, retry, kind, api_key, max_tokens=budget)
        stats.input_tokens += stats2.input_tokens
        stats.output_tokens += stats2.output_tokens
        stats.cost_usd += stats2.cost_usd
        stats.stop_reason = stats2.stop_reason
        try:
            return _coerce_edit(text), stats
        except Exception as e:
            logger.error(f"{log_label} parse failed (stop={stats2.stop_reason}): {e}")
            raise AnalystError(error_msg)


def plan_edit_with_stats(
    context: dict, api_key: Optional[str] = None
) -> Tuple[PlanEdit, CallStats]:
    """Turn a free-text instruction + current workouts into a structured PlanEdit
    (proposed only — not applied). One retry on a parse miss, else AnalystError."""
    return _plan_ops_with_stats(
        context, api_key,
        system=SYSTEM_PLAN_EDIT, kind="plan_edit", log_label="PLAN_EDIT",
        error_msg="Не вдалось зрозуміти зміну. Спробуй переформулювати.",
    )


async def run_plan_edit(
    session, *, user_id: int, instruction: str, api_key: Optional[str] = None,
    pending: Optional[dict] = None,
):
    """Propose changes to the active plan from a free-text instruction (does NOT apply —
    the caller confirms first). Returns (plan, PlanEdit). Logs ReportLog(kind="plan_edit").

    ``pending`` (ST-23) is this user's still-unconfirmed proposal (the stored
    ``repository.get_pending_plan_edit`` dict), turning the call into a **dialogue turn
    about that proposal** rather than a fresh, context-free edit: the model either answers
    a question about it (``PlanEdit.answer`` filled, ``operations`` empty — the caller
    keeps the proposal alive) or returns a complete replacement proposal. Nothing was
    applied, so ``upcoming`` is still the pre-proposal plan and a correction must come
    back as a FULL operation set, not a delta — spelled out in ``SYSTEM_PLAN_EDIT``."""
    from fastapi.concurrency import run_in_threadpool

    from app.garmin import repository

    plan = await repository.get_active_plan(session, user_id)
    if plan is None:
        raise AnalystError("Немає активної програми. Створи її на сторінці /plan у вебі.")
    ws = await repository.list_workouts(session, plan.id, upcoming_only=True)
    # Distinct strength templates already in the plan (Day 1/Day 2) — so the model can add
    # a strength day referencing the right saved workout to clone.
    templates: dict = {}
    for w in await repository.list_workouts(session, plan.id):
        if w.type == "strength" and w.garmin_template_id:
            templates.setdefault(w.garmin_template_id, w.description or "Силова")
    # For each template, pull its exercise list (best-effort — a bound provider; a Garmin
    # outage just omits it) so the model can generate a session "similar to Day 1/2 for
    # <focus>" by adapting the real exercises via swap_exercise ops.
    strength_templates = []
    for tid, nm in templates.items():
        entry = {"id": tid, "name": nm}
        try:
            from app.garmin import client, workout_export
            raw = await run_in_threadpool(client.fetch_workout_full, tid)
            if raw:
                entry["exercises"] = workout_export.read_exercises(raw)
                # Full block structure (sets/rest/weight per superset) so "схоже на Day 1"
                # generation can mirror the template's real loading, not just its exercises.
                entry["blocks"] = workout_export.read_blocks(raw)
        except Exception:
            logger.debug(f"template {tid} exercises unavailable", exc_info=True)
        strength_templates.append(entry)
    # Valid exercise-name variants for the categories that appear in the plan's templates —
    # so a swap/generation picks a real Garmin name (not a hallucination that gets dropped
    # to a bare category on save). Bounded to the plan's categories, not the whole catalog.
    variant_cats = {(e.get("category") or "").upper()
                    for t in strength_templates for e in t.get("exercises", [])}
    exercise_variants = {c: v for c in sorted(variant_cats)
                         if c and (v := exercises.exercises_for(c))}
    today = dt.date.today()
    # "upcoming" only ever holds still-planned sessions dated today or later, so a request
    # to duplicate/repeat a PAST session (missed, done, skipped — "те саме, що вчора
    # пропустив") gave the model nothing to copy: it had to invent steps from scratch,
    # and its guess routinely disagreed with the distance it also stated (caught, but only
    # after the fact, by app.plansteps' dist/steps reconciliation). Recent past sessions
    # carry their REAL steps so such a request can be answered by copying them verbatim.
    recent_rows = await repository.recent_plan_workouts(
        session, user_id, days=RECENT_EDIT_WINDOW_DAYS, today=today)
    today_s = today.isoformat()
    recent = [
        {"date": w.date, "type": w.type, "status": w.status, "dist_km": w.dist_km,
         "description": w.description, "steps": w.steps}
        for w in recent_rows if w.date < today_s
    ]
    context = {
        "today": today_s,
        "instruction": instruction,
        "upcoming": [{"date": w.date, "type": w.type, "dist_km": w.dist_km,
                      "description": w.description,
                      "garmin_template_id": w.garmin_template_id} for w in ws],
        # Past sessions (status done/missed/skipped/partial) with their ACTUAL steps — see
        # the comment above. Empty when the plan started less than the window ago.
        "recent": recent,
        "strength_templates": strength_templates,
        # valid Garmin exercise category codes — the vocabulary for both swap_exercise and
        # from-scratch strength generation (always provided so "згенеруй силову" works even
        # when the plan has no strength day yet)
        "exercise_categories": exercises.CATEGORIES,
        # valid exercise-name variants per category in the plan's templates (may be empty
        # without the catalog); an invalid name is otherwise dropped to a bare category
        "exercise_variants": exercise_variants,
        # NF-34: periods already declared, so a follow-up edit ("а перенеси ще й довгу")
        # doesn't re-propose the same trip — and doesn't schedule into it.
        "away": await away_db.build_context(session, user_id),
        # The plan's weekly shape, so «3 пробіжки замість 2» is answered with a `schedule`
        # change (a rebuild) built on the days it has now, not a third session per week.
        "schedule": planschedule.current(plan),
    }
    if pending:
        context["pending"] = {
            "instruction": pending.get("instruction"),
            "summary": pending.get("summary"),
            "operations": pending.get("ops") or [],
            "alt_summary": pending.get("alt_summary"),
            "thread": pending.get("thread") or [],
            "schedule": pending.get("schedule"),
        }
    # A follow-up is marked in the stored question so the web-chat transcript (and /me's
    # report_logs) reads as a thread rather than a series of unrelated edit requests.
    logged_q = (f"↳ {instruction}" if pending else instruction)[:200]
    try:
        edit, stats = await _run_claude(
            plan_edit_with_stats, context, api_key, session=session, user_id=user_id)
    except AnalystError as e:
        await repository.log_report(
            session, user_id=user_id, kind="plan_edit", model=MODEL_PLAN, ok=False,
            question=logged_q, error=str(e)[:512],
        )
        raise
    await repository.log_report(
        session, user_id=user_id, kind=stats.kind, model=stats.model,
        input_tokens=stats.input_tokens, output_tokens=stats.output_tokens,
        cost_usd=stats.cost_usd, ok=True, cached=stats.cached,
        question=logged_q,
        # a question-only turn has no proposal of its own — log the answer as the reply
        report_text=(edit.summary if edit.operations else (edit.answer or edit.summary)),
    )
    _log_plan_edit(user_id, plan.id, instruction, pending, edit)
    return plan, edit


def _log_plan_edit(user_id: int, plan_id: int, instruction: str, pending, edit) -> None:
    """What the editor PROPOSED (nothing is applied until the confirm) — the request, the
    op count per set, and one line per op. report_logs keeps only the summary text."""
    ops = edit.operations or []
    alt = edit.alt_operations or []
    logger.info(
        f"PLAN_EDIT proposed user={user_id} plan={plan_id} "
        f"{'follow-up' if pending else 'new'}: \"{planlog.clip(instruction)}\" → "
        f"ops={len(ops)} alt={len(alt)} risky={bool(edit.risky)} "
        f"schedule={'yes' if edit.schedule else 'no'} "
        f"away={'yes' if edit.away else 'no'} "
        f"answer_only={'yes' if not ops and edit.answer else 'no'}")
    for op in ops:
        logger.info(f"PLAN_EDIT op user={user_id}: {planlog.describe_op(op)}")
    for op in alt:
        logger.info(f"PLAN_EDIT alt user={user_id}: {planlog.describe_op(op)}")
    if edit.summary:
        logger.info(f"PLAN_EDIT summary user={user_id}: {planlog.clip(edit.summary, 400)}")


# ---------- ADAPTIVE PLAN (EP-02) ----------

ADAPT_WINDOW_DAYS_DEFAULT = 14
ADAPT_COMPLIANCE_WEEKS = 3

# ST-07 adjust level: per-plan bounds on how boldly adaptation may change workouts.
# Stored in TrainingPlan.intake["adjust_level"]; plans predating the field fall back
# to a goal-derived default (a race plan is conservative, a health plan flexible).
ADJUST_LEVELS = ("off", "conservative", "flexible")
ADAPT_TAPER_DAYS = 14              # ≤ this many days to target_date → taper rules
ADAPT_CONS_MOVE_MAX_DAYS = 2       # conservative: move at most this many days
ADAPT_CONS_DIST_MIN_FRAC = 0.7     # conservative: a modify may cut volume ≤30%
ADAPT_TAPER_DIST_MIN_FRAC = 0.85   # taper: only minimal easing (≤15%)
# Adaptation corrects the plan it was given; it never invents activity. SYSTEM_PLAN_ADAPT
# says so, but a prompt is not a guard: on a `flexible` plan the level filter below used to
# pass every operation through untouched, so an `add` the model produced anyway reached the
# confirm buttons — that is how a second `long` landed in a week that already had one.
# Same white-list shape as _WEATHER_ALLOWED_ACTIONS / _SICK_ALLOWED_ACTIONS.
_ADAPT_ALLOWED_ACTIONS = {"move", "modify", "skip"}


def plan_adjust_level(plan) -> str:
    """The plan's adaptation level, defaulting by goal when unset: a plan with a
    ``target_date`` (race prep) is *conservative*, an open-ended one *flexible*."""
    lvl = ((plan.intake or {}).get("adjust_level") or "").lower()
    if lvl in ADJUST_LEVELS:
        return lvl
    return "conservative" if plan.target_date else "flexible"


def _days_to_target(target_date, today: dt.date):
    try:
        return (dt.date.fromisoformat(target_date) - today).days
    except (TypeError, ValueError):
        return None


def _filter_ops_to_level(ops: list, level: str, dist_by_date: dict, days_to_target) -> list:
    """Drop operations that exceed the plan's adjust level — the guard behind the
    prompt (the model may overstep; ops outside the bounds must never reach the
    confirm buttons, same idea as ``_filter_ops_to_window``).

    Both levels are first held to ``_ADAPT_ALLOWED_ACTIONS`` — adaptation may reshape the
    plan, never invent a session. On top of that, conservative: only ``modify`` (volume cut
    ≤30% of the planned distance) and ``move`` by ≤2 days; within the taper
    (≤``ADAPT_TAPER_DAYS`` to target) moves are dropped too and a cut may be ≤15%.
    flexible: any allowed action (window filter only).
    """
    ops = [op for op in ops if op.action in _ADAPT_ALLOWED_ACTIONS]
    if level == "flexible":
        return ops
    if level != "conservative":       # "off" never reaches the model; fail closed
        return []
    taper = days_to_target is not None and 0 <= days_to_target <= ADAPT_TAPER_DAYS
    min_frac = ADAPT_TAPER_DIST_MIN_FRAC if taper else ADAPT_CONS_DIST_MIN_FRAC
    kept = []
    for op in ops:
        if op.action == "move" and not taper:
            try:
                delta = abs((dt.date.fromisoformat(op.to_date)
                             - dt.date.fromisoformat(op.date)).days)
            except (TypeError, ValueError):
                continue
            if delta <= ADAPT_CONS_MOVE_MAX_DAYS:
                kept.append(op)
        elif op.action == "modify":
            orig = dist_by_date.get(op.date)
            if op.dist_km is not None and orig and op.dist_km < orig * min_frac:
                continue
            kept.append(op)
    return kept


def _due_so_far(bucket: dict) -> dict:
    """Re-cut one ``weekly_compliance`` bucket so ``total`` counts only the sessions that
    have actually come due, with what is still ahead carried separately as ``remaining``.

    The prompts read ``done < total`` as "missed sessions". For a week that is over that
    is true; for the CURRENT week it is not — on Wednesday the back half of the week is
    still planned, and a raw 2/5 told the coach the athlete had skipped three sessions
    and (per SYSTEM_PLAN_ADAPT) to stop adding volume. The morning and deload checks run
    every day, so that misread was the normal case, not an edge one.
    """
    remaining = bucket.get("remaining") or 0
    out = {k: v for k, v in bucket.items() if k != "remaining"}
    if not remaining:
        return out
    # max(): a future session marked done by hand (ST-21) is not counted in `remaining`,
    # so the subtraction can never drop below what is already done — but clamp anyway
    # rather than hand the model a 3/2 week.
    out["total"] = max(bucket.get("total", 0) - remaining, out.get("done", 0))
    out["remaining"] = remaining
    return out


def _recent_compliance(compliance: dict, weeks: int = ADAPT_COMPLIANCE_WEEKS,
                       today: Optional[dt.date] = None) -> dict:
    """Slice a ``weekly_compliance`` dict down to the most recent ``weeks`` ISO weeks
    (week strings sort lexically in date order), each re-cut by :func:`_due_so_far`.

    ``weekly_compliance`` buckets every week the plan touches, future ones included
    (needed for the ``/plan`` week-by-week view) — so without a cutoff, "last N keys"
    on a plan scheduled months ahead grabs upcoming, not-yet-run weeks (always 0 done)
    instead of the actually-recent past. Drop anything after the current ISO week first.
    """
    if not compliance:
        return {}
    current_week = (today or dt.date.today()).strftime("%G-W%V")
    past = {k: v for k, v in compliance.items() if k <= current_week}
    return {k: _due_so_far(v) for k, v in sorted(past.items())[-weeks:]}


def _in_adapt_window(date_s, today: dt.date, window_days: int) -> bool:
    try:
        d = dt.date.fromisoformat(date_s)
    except (TypeError, ValueError):
        return False
    return today <= d <= today + dt.timedelta(days=window_days)


def _filter_ops_to_window(ops: list, today: dt.date, window_days: int) -> list:
    """Drop operations whose target date falls outside the adaptation window — a
    guardrail so the model can't rewrite the whole plan (see EP-02 pitfalls)."""
    return [op for op in ops if _in_adapt_window(op.date, today, window_days)]


def plan_adapt_with_stats(
    context: dict, api_key: Optional[str] = None
) -> Tuple[PlanEdit, CallStats]:
    """Propose a plan correction (or none) from recovery/compliance signals — same JSON
    schema as ``plan_edit_with_stats`` (``PlanEdit``). One retry on a parse miss."""
    return _plan_ops_with_stats(
        context, api_key,
        system=SYSTEM_PLAN_ADAPT, kind="adapt", log_label="PLAN_ADAPT",
        error_msg="Не вдалось сформувати пропозицію адаптації плану.",
    )


async def _intensity_context(session, user_id: int) -> Optional[dict]:
    """NF-24 context for the adaptation prompt, or ``None``. Imported lazily from
    ``analysis.reports`` (which owns the builder) to keep the plans/reports import edge
    one-directional at module load."""
    from app.analysis.reports import build_intensity_context

    return await build_intensity_context(session, user_id=user_id) or None


async def run_plan_adaptation(
    session, *, user_id: int, api_key: Optional[str] = None,
    trigger: str = "weekly", window_days: int = ADAPT_WINDOW_DAYS_DEFAULT,
    risk: Optional[dict] = None, today: Optional[dt.date] = None,
    calibration: Optional[dict] = None,
):
    """Look at the active plan's upcoming window, compliance (EP-01) and recovery/load
    signals; propose a correction (empty ``operations`` if the plan is fine). Does NOT
    apply the change — the caller confirms via bot buttons, same as :func:`run_plan_edit`.

    Returns ``(plan, PlanEdit)``, ``(None, None)`` when there's no active plan, or
    ``(plan, None)`` when the plan's adjust level is "off" (no Claude call, no log —
    adaptation is disabled for this plan). Logs ``ReportLog(kind="adapt")`` on every
    real call (even a no-op) so adaptation cost is tracked. ``trigger`` picks the
    prompt framing ("weekly" review of the next ``window_days`` vs a "morning" one-off
    nudge, called with ``window_days=0`` so only today's session is in scope, or
    "deload" — NF-09, an already-confirmed injury/health risk signal turned into a
    concrete correction, called with ``risk`` set);
    ``window_days`` also bounds which operation dates are kept — anything the model
    proposes outside ``today..today+window_days`` is dropped. The plan's adjust level
    (ST-07) further bounds *what* the kept operations may do — see
    :func:`_filter_ops_to_level`. ``risk`` (NF-09, optional) is the pre-computed
    ``{"injury": injury.to_context(...), "health": health.to_context(...)["alerts"]}``
    slice from the zero-LLM detectors — folded into the prompt as already-confirmed
    evidence, not re-derived here. ``today`` (ST-14) is the athlete's OWN date; every
    caller that knows it must pass it, or the window, the compliance cutoff and the
    freshness of the fitness snapshot are all measured against the server's day instead
    of the one the athlete is living in. ``calibration`` (with ``trigger="calibration"``)
    is ``stepmatch.calibration``'s verdict on the session just run plus its date/type —
    every working step missed on the same side, so the pace TARGETS of the upcoming
    structured sessions are what gets re-set, not the volume.
    """
    from app.garmin import repository

    plan = await repository.get_active_plan(session, user_id)
    if plan is None:
        return None, None
    level = plan_adjust_level(plan)
    if level == "off":
        logger.debug(f"ADAPT skip user={user_id}: adjust_level=off")
        return plan, None

    today = today or dt.date.today()
    window_end = (today + dt.timedelta(days=window_days)).isoformat()
    ws = [w for w in await repository.list_workouts(
              session, plan.id, upcoming_only=True, today=today)
          if w.date <= window_end]
    compliance = _recent_compliance(
        await repository.weekly_compliance(session, plan.id, today), today=today)
    fitness = await build_fitness_context(session, user_id, today=today)
    multisport = await _build_multisport(session, user_id)
    days_to_target = _days_to_target(plan.target_date, today)
    # Subjective check-ins (EP-12 phase 2): rising effort for the same pace / a recurring
    # niggle is a reason to ease even when the objective load looks fine. Not cached (adapt
    # is deliberately un-cached), so no cache-key wiring needed.
    from app import subjective as subjective_mod
    subj_runs = await repository.recent_subjective_runs(
        session, user_id, days=subjective_mod.WINDOW_DAYS)
    # Step-level plan-vs-actual (NF-14): a low hit-rate on structured sessions is a
    # calibration signal (targets are set too fast/slow), not the same thing as a missed
    # or partial session — feed it alongside compliance, not instead of it.
    from app import stepmatch
    step_match = stepmatch.aggregate(await repository.recent_step_match(session, plan.id))
    # Forward load forecast (NF-20): this ISO week's forecast load/ACWR from the plan
    # itself, already computed — the model reads it, it doesn't re-derive it.
    load_forecast = await repository.load_forecast(session, user_id, today=today)
    context = {
        "today": today.isoformat(),
        "trigger": trigger,
        "window_days": window_days,
        "adjust_level": level,
        "target_date": plan.target_date,
        "days_to_target": days_to_target,
        # A structured session carries its steps: re-setting a pace target means sending
        # them back changed, and the model can't keep a structure it was never shown.
        "upcoming": [{"date": w.date, "type": w.type, "dist_km": w.dist_km,
                      "description": w.description,
                      **({"steps": w.steps} if stepmatch.work_pace(w.steps) else {})}
                     for w in ws],
        "compliance": compliance or None,
        "fitness": fitness or None,
        "multisport": multisport,
        "season": (plan.intake or {}).get("season") or None,
        "subjective": subjective_mod.summarize(subj_runs),
        "step_match": step_match,
        "risk": risk or None,
        "calibration": calibration or None,
        "load_forecast": load_forecast,
        # NF-24: the SHAPE of the load, not just its size. Adaptation could previously only
        # move or shrink sessions; with the distribution in hand, a drift into the grey zone
        # becomes "slow the easy runs down", which is the correct fix and costs no volume.
        "intensity": await _intensity_context(session, user_id),
        # EP-18: adaptation is where a remembered constraint pays off most — "intervals in
        # the heat get abandoned" should stop the model from proposing them again.
        "athlete_profile": await profile_db.build_context(session, user_id),
        # NF-34: missed sessions inside a declared absence are not a compliance problem to
        # adapt away — without this the weekly review "fixes" a vacation.
        "away": await away_db.build_context(session, user_id),
    }
    try:
        edit, stats = await _run_claude(
            plan_adapt_with_stats, context, api_key, session=session, user_id=user_id)
    except AnalystError as e:
        await repository.log_report(
            session, user_id=user_id, kind="adapt", model=MODEL_PLAN, ok=False,
            question=f"adapt:{trigger}", error=str(e)[:512],
        )
        raise
    dist_by_date = {w.date: w.dist_km for w in ws}
    edit.operations = _filter_ops_to_level(
        _filter_ops_to_window(edit.operations, today, window_days),
        level, dist_by_date, days_to_target)
    if edit.alt_operations:
        edit.alt_operations = _filter_ops_to_level(
            _filter_ops_to_window(edit.alt_operations, today, window_days),
            level, dist_by_date, days_to_target)
    await repository.log_report(
        session, user_id=user_id, kind=stats.kind, model=stats.model,
        input_tokens=stats.input_tokens, output_tokens=stats.output_tokens,
        cost_usd=stats.cost_usd, ok=True, cached=stats.cached,
        question=f"adapt:{trigger}", report_text=edit.summary,
    )
    return plan, edit


# ---------- WEATHER-AWARE PLANNING (EP-13) ----------

WEATHER_CONTEXT_DAYS = 7          # how far ahead the forecast context reaches
_WEATHER_ALLOWED_ACTIONS = {"move", "modify"}   # never skip/add for weather


def _with_weekday(items: list, key: str = "date") -> list:
    """Copy ``items`` with a Ukrainian nominative weekday name added (e.g. "субота") —
    the free-text summary needs to NAME the day, not just place it relative to today,
    so ``daterel.annotate``'s "сьогодні/через N дн" labels don't fit here. Without an
    explicit weekday the model computes one itself from the ISO date and gets it wrong
    often enough to mislabel both the conflict day and the day it moves the session to."""
    out = []
    for it in items:
        if isinstance(it, dict) and it.get(key):
            wd = daterel.weekday(it[key], full=True)
            if wd:
                it = {**it, "weekday": wd}
        out.append(it)
    return out


def _filter_weather_ops(ops: list, today: dt.date, decision_days: int) -> list:
    """Keep only move/modify operations dated within the decision window — the guard
    behind the prompt (EP-02/EP-13 pitfall: the model may overstep). Weather is never a
    reason to cancel (skip) or invent (add) a session."""
    return [op for op in _filter_ops_to_window(ops, today, decision_days)
            if op.action in _WEATHER_ALLOWED_ACTIONS]


def weather_plan_with_stats(
    context: dict, api_key: Optional[str] = None
) -> Tuple[PlanEdit, CallStats]:
    """Propose a weather-driven plan correction (or none) — same JSON schema as the plan
    edit/adapt calls (``PlanEdit``). One retry on a parse miss."""
    model = MODEL_PLAN
    text, stats = _complete(
        model, SYSTEM_WEATHER_PLAN, context, "weather", api_key, max_tokens=1500)
    try:
        return _coerce_edit(text), stats
    except Exception:
        retry = dict(context, _note="Поверни ЛИШЕ валідний JSON за схемою, без тексту навколо.")
        text, stats2 = _complete(
            model, SYSTEM_WEATHER_PLAN, retry, "weather", api_key, max_tokens=1500
        )
        stats.input_tokens += stats2.input_tokens
        stats.output_tokens += stats2.output_tokens
        stats.cost_usd += stats2.cost_usd
        try:
            return _coerce_edit(text), stats
        except Exception as e:
            logger.error(f"WEATHER parse failed: {e}")
            raise AnalystError("Не вдалось сформувати погодну пропозицію.")


async def run_weather_plan_check(
    session, *, user_id: int, forecast: list, conflicts: list,
    decision_days: int, api_key: Optional[str] = None,
):
    """Given a pre-computed weather ``conflicts`` list (a key session on an extreme day),
    ask Claude to propose a minimal move/modify. Callers must only invoke this when
    ``conflicts`` is non-empty (so the no-conflict path stays silent + free — EP-13 AC).

    Returns ``(plan, PlanEdit)``, or ``(None, None)`` when there's no active plan. Ops are
    filtered to move/modify within ``today..today+decision_days`` (never skip/add — weather
    doesn't cancel training). Logs ``ReportLog(kind="weather")``. Does NOT apply the change
    — the caller confirms via the same bot buttons as EP-02 adaptation."""
    from app.garmin import repository

    plan = await repository.get_active_plan(session, user_id)
    if plan is None:
        return None, None

    today = dt.date.today()
    window_end = (today + dt.timedelta(days=WEATHER_CONTEXT_DAYS)).isoformat()
    ws = [w for w in await repository.list_workouts(session, plan.id, upcoming_only=True)
          if w.date <= window_end]
    upcoming = [{"date": w.date, "type": w.type, "dist_km": w.dist_km,
                 "description": w.description} for w in ws]
    context = {
        **daterel.today_context(today),
        "decision_days": decision_days,
        # weekday-annotated — the model must not compute weekdays itself: it gets them
        # wrong in the free-text summary even when the deterministic before→after line
        # we render separately (from the same dates) is correct. See _with_weekday.
        "upcoming": _with_weekday(upcoming),
        "forecast": _with_weekday(forecast),
        "conflicts": _with_weekday(conflicts),
        # NF-34: moving a session out of the rain is pointless when the athlete is away
        # those days — and proposing it is a DM that costs attention for nothing.
        "away": await away_db.build_context(session, user_id, today),
    }
    # NF-31: whether this athlete is heat/altitude-acclimated right now — the same forecast
    # is a different problem for each. Absent without data (older watches).
    from app import acclimation as acclim_mod
    acclim = acclim_mod.weather_context(acclim_mod.status(
        await repository.read_history(session, user_id, days=14), today=today))
    if acclim:
        context["acclimation"] = acclim
    try:
        edit, stats = await _run_claude(
            weather_plan_with_stats, context, api_key, session=session, user_id=user_id)
    except AnalystError as e:
        await repository.log_report(
            session, user_id=user_id, kind="weather", model=MODEL_PLAN, ok=False,
            question="weather", error=str(e)[:512],
        )
        raise
    edit.operations = _filter_weather_ops(edit.operations, today, decision_days)
    edit.alt_operations = None   # weather proposals are already the safe option
    await repository.log_report(
        session, user_id=user_id, kind=stats.kind, model=stats.model,
        input_tokens=stats.input_tokens, output_tokens=stats.output_tokens,
        cost_usd=stats.cost_usd, ok=True, cached=stats.cached,
        question="weather", report_text=edit.summary,
    )
    return plan, edit


# ---------- SICK / TRAVEL MODE (NF-03) ----------

SICK_WINDOW_DAYS = 14        # how far ahead the rebuild may touch dates
SICK_LOOKBACK_DAYS = 14      # how far back an already-missed (still "planned") date may be
_SICK_ALLOWED_ACTIONS = {"move", "modify", "skip"}   # never add/swap_exercise


def _filter_sick_ops(ops: list, today: dt.date) -> list:
    """Keep only move/modify/skip operations dated within
    today-SICK_LOOKBACK_DAYS..today+SICK_WINDOW_DAYS — a rebuild touches the current
    block, never the whole plan (mirrors the weather/adapt window guards)."""
    lo = today - dt.timedelta(days=SICK_LOOKBACK_DAYS)
    hi = today + dt.timedelta(days=SICK_WINDOW_DAYS)
    kept = []
    for op in ops:
        if op.action not in _SICK_ALLOWED_ACTIONS:
            continue
        try:
            d = dt.date.fromisoformat(op.date)
        except (TypeError, ValueError):
            continue
        if lo <= d <= hi:
            kept.append(op)
    return kept


def sick_with_stats(
    context: dict, api_key: Optional[str] = None
) -> Tuple[PlanEdit, CallStats]:
    """Propose a sick/travel-mode block rebuild — same JSON schema as the other plan-ops
    calls (``PlanEdit``). One retry on a parse miss."""
    return _plan_ops_with_stats(
        context, api_key,
        system=SYSTEM_SICK, kind="sick", log_label="SICK",
        error_msg="Не вдалось сформувати пропозицію перебудови плану.",
    )


async def run_sick_check(
    session, *, user_id: int, api_key: Optional[str] = None, days_missed: int = 0,
):
    """NF-03: rebuild the current plan block after illness/travel — shift the long run,
    cancel this week's intensity, re-ramp by the 10%-rule. Triggered by the ``/sick``
    command (``days_missed`` from free text, 0 if unspecified) or, in the future, an
    EP-08-style detector. Returns ``(plan, PlanEdit)``, or ``(None, None)`` when there's
    no active plan. Does NOT apply the change — the caller confirms via the same bot
    buttons as a regular plan edit. Logs ``ReportLog(kind="sick")``. Not dedup-cached
    (like the other plan-ops calls) — a repeat call may see fresher upcoming workouts."""
    from app.garmin import repository

    plan = await repository.get_active_plan(session, user_id)
    if plan is None:
        return None, None

    today = dt.date.today()
    lo = (today - dt.timedelta(days=SICK_LOOKBACK_DAYS)).isoformat()
    hi = (today + dt.timedelta(days=SICK_WINDOW_DAYS)).isoformat()
    ws = [w for w in await repository.list_workouts(session, plan.id)
          if lo <= w.date <= hi and w.status != "done"]
    days_to_target = _days_to_target(plan.target_date, today)
    context = {
        "today": today.isoformat(),
        "days_missed": max(0, days_missed),
        "window_days": SICK_WINDOW_DAYS,
        "target_date": plan.target_date,
        "days_to_target": days_to_target,
        "upcoming": [{"date": w.date, "type": w.type, "dist_km": w.dist_km,
                      "description": w.description} for w in ws],
        # NF-34: /sick covers travel too, so a declared period says exactly which days are
        # gone and what the body was doing on them.
        "away": await away_db.build_context(session, user_id, today),
    }
    try:
        edit, stats = await _run_claude(
            sick_with_stats, context, api_key, session=session, user_id=user_id)
    except AnalystError as e:
        await repository.log_report(
            session, user_id=user_id, kind="sick", model=MODEL_PLAN, ok=False,
            question=f"sick:{days_missed}", error=str(e)[:512],
        )
        raise
    edit.operations = _filter_sick_ops(edit.operations, today)
    edit.alt_operations = None   # sick-mode proposals are already the conservative option
    await repository.log_report(
        session, user_id=user_id, kind=stats.kind, model=stats.model,
        input_tokens=stats.input_tokens, output_tokens=stats.output_tokens,
        cost_usd=stats.cost_usd, ok=True, cached=stats.cached,
        question=f"sick:{days_missed}", report_text=edit.summary,
    )
    return plan, edit

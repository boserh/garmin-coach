"""ORM models — history, cost tracking, and bot state.

Dates are stored as ISO strings (``YYYY-MM-DD``) to match the payload shape used
throughout the app. These are the persistence models only; the API/payload shape
lives in ``app.garmin.schemas`` and is mapped across in the repository.
"""
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    """A web-login account that owns its own Garmin/Claude credentials and data.

    Login is via ``email`` + bcrypt ``password_hash``. Upstream credentials are
    stored encrypted (Fernet tokens, see ``app.core.crypto``); ``telegram_chat_id``
    is a routing identifier (kept plaintext + indexed so the bot can look a user up
    by an incoming chat id), not a secret."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    # Self-registered accounts start unapproved and cannot log in until an admin
    # approves them. Admin/CLI-created accounts are approved on creation.
    is_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    # An admin can deactivate an account (block login + bot, keep its data) and
    # reactivate it later. Distinct from approval: active=False is a deliberate off.
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # The singleton read-only walkthrough account (see app.demo) — seeded fake data,
    # never a real Garmin/Claude call. app.db.users.eligible_users excludes it from every
    # background job; app.core.auth.current_user + app.garmin.runtime.user_runtime +
    # app.analysis.client._get_client all refuse to touch the network for it, and several
    # routers short-circuit its POST actions with a canned response before reaching those
    # choke points at all.
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)

    # Encrypted upstream credentials (Fernet tokens); null until the user fills them in.
    garmin_email_enc: Mapped[Optional[str]] = mapped_column(Text)
    garmin_password_enc: Mapped[Optional[str]] = mapped_column(Text)
    anthropic_key_enc: Mapped[Optional[str]] = mapped_column(Text)
    garth_token_enc: Mapped[Optional[str]] = mapped_column(Text)  # dumped garth session
    # Garmin's official Personal API key (see app.garmin.personal_api). Optional and
    # additive: it serves the reads it covers, the gconn session above serves the rest.
    garmin_personal_key_enc: Mapped[Optional[str]] = mapped_column(Text)

    # Set when a live Garmin login fails with a credentials error (not MFA, not a
    # transient/network blip). While True, every Garmin-touching flow short-circuits
    # instead of retrying against Garmin with a known-bad password (see
    # app.garmin.runtime.user_runtime) — cleared automatically the next time the user
    # saves a changed Garmin email/password in /settings.
    garmin_creds_invalid: Mapped[bool] = mapped_column(Boolean, default=False)

    telegram_chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, unique=True, index=True)

    @property
    def has_garmin_setup(self) -> bool:
        """Whether this account has any usable Garmin credential stored — an
        email+password pair or a resumable garth session. Used to route a fresh
        registration to /settings instead of an empty /dashboard."""
        return bool((self.garmin_email_enc and self.garmin_password_enc) or self.garth_token_enc)

    @property
    def setup_complete(self) -> bool:
        """Whether the three things the coach cannot run without are in place: Garmin
        credentials it can still use, a Claude key, and a linked Telegram chat. Drives
        the /onboarding checklist, its nav entry and the dashboard banner — see
        app.onboarding for the per-step detail. A password Garmin has since rejected
        counts as missing: the sync is stopped either way."""
        return bool(
            self.has_garmin_setup
            and not self.garmin_creds_invalid
            and self.anthropic_key_enc
            and self.telegram_chat_id
        )

    # Location for the morning report's weather lookup. ``weather_location`` is the
    # geocoded display name ("City, Country"); lat/lon are resolved once on save (see
    # app.weather.geocode) so the morning job needs no extra geocoding. Null → no weather.
    weather_location: Mapped[Optional[str]] = mapped_column(String(128))
    latitude: Mapped[Optional[float]] = mapped_column(Float)
    longitude: Mapped[Optional[float]] = mapped_column(Float)

    # Master switch for pushing plan workouts to the Garmin-Connect calendar. Off → all
    # automatic sync hooks skip this user (the manual push-plan CLI still works). Lets a
    # user generate + validate a plan first, then enable pushing.
    garmin_sync_enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    # Master switch for the adaptive-plan hooks (weekly review + morning nudge, EP-02).
    # Off → plan_adapt_job and the morning readiness check skip this user entirely.
    plan_adapt_enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    # Master switch for proactive health alerts (EP-08 — sustained recovery anomalies vs
    # the user's personal baseline). Off → the morning tick's health check skips this user.
    alerts_enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    # Master switch for the daytime mood/energy check-in (NF-35). Off by default — this is
    # a second daily ping on top of the evening lifestyle log, and only worth the interrupt
    # for someone actually curious about their own cycles.
    mood_tracking_enabled: Mapped[bool] = mapped_column(Boolean, default=False)

    # ST-14: this user's own IANA timezone (validated via zoneinfo.ZoneInfo on save).
    # Per-user checks in bot/jobs.py (the morning window, once-a-day/week/month bot_state
    # guard dates) read this instead of the hardcoded Europe/Warsaw — a traveling user or a
    # second user outside CET gets their morning report in THEIR morning, not the process's.
    # The run_daily-scheduled jobs themselves (weekly digest hour, plan-sync hour, ...) stay
    # on the process timezone in v1 — see CLAUDE.md ST-14 notes.
    timezone: Mapped[str] = mapped_column(String(64), default="Europe/Warsaw")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class DailyMetric(Base):
    """One row per day of recovery/sleep metrics. Past days are immutable, so
    this doubles as the day-level cache (serve from here instead of Garmin)."""

    __tablename__ = "daily_metrics"
    __table_args__ = (UniqueConstraint("user_id", "date", name="uq_daily_user_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[str] = mapped_column(String(10), index=True)

    sleep_score: Mapped[Optional[int]] = mapped_column(Integer)
    sleep_h: Mapped[Optional[float]] = mapped_column(Float)
    deep_h: Mapped[Optional[float]] = mapped_column(Float)
    rem_h: Mapped[Optional[float]] = mapped_column(Float)
    light_h: Mapped[Optional[float]] = mapped_column(Float)
    awake_h: Mapped[Optional[float]] = mapped_column(Float)
    hrv_avg: Mapped[Optional[int]] = mapped_column(Integer)
    hrv_status: Mapped[Optional[str]] = mapped_column(String(32))
    stress_avg: Mapped[Optional[int]] = mapped_column(Integer)
    stress_max: Mapped[Optional[int]] = mapped_column(Integer)
    bb_charged: Mapped[Optional[int]] = mapped_column(Integer)
    bb_drained: Mapped[Optional[int]] = mapped_column(Integer)
    # Extra scalar metrics we fetch but don't model as columns (RHR, SpO2, respiration,
    # skin-temp deviation, training readiness, ACWR, HRV detail …). Compact dict, no arrays.
    extra: Mapped[Optional[dict]] = mapped_column(JSON)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class ActivityRecord(Base):
    """One row per Garmin activity. ``exercises`` holds the strength-set
    breakdown (muscle groups / per-exercise counts) as JSON."""

    __tablename__ = "activities"
    __table_args__ = (
        UniqueConstraint("user_id", "activity_id", name="uq_activity_user_aid"),
        # PERF-03 index audit: reads filter user_id and order by date (see repository).
        Index("ix_activities_user_date", "user_id", "date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    activity_id: Mapped[int] = mapped_column(BigInteger, index=True)
    date: Mapped[Optional[str]] = mapped_column(String(10), index=True)
    type: Mapped[Optional[str]] = mapped_column(String(64))
    dur_min: Mapped[Optional[float]] = mapped_column(Float)
    dist_km: Mapped[Optional[float]] = mapped_column(Float)
    avg_hr: Mapped[Optional[int]] = mapped_column(Integer)
    max_hr: Mapped[Optional[int]] = mapped_column(Integer)
    load: Mapped[Optional[float]] = mapped_column(Float)
    exercises: Mapped[Optional[dict]] = mapped_column(JSON)
    # Per-point pace/HR series for runs ([{d, p, hr}, ...]); null for other types.
    series: Mapped[Optional[list]] = mapped_column(JSON)
    # Claude's on-demand analysis of this activity (/activity); null until requested.
    analysis: Mapped[Optional[str]] = mapped_column(Text)
    # Post-run subjective check-in (EP-12): {rpe: 1-10, pain?: bool, note?: str} — the
    # runner's felt effort + any niggle, captured via inline buttons after auto-analysis
    # (re-tap overwrites). Null until answered; silence is a valid non-answer.
    subjective: Mapped[Optional[dict]] = mapped_column(JSON)
    # NF-14: step-level plan-vs-actual — {steps_hit, steps_total, misses:[{step,planned,
    # actual}]} from app.stepmatch, computed once the run is matched to a session we
    # pushed with structured steps. Null when there's nothing structured to compare
    # (free run, no match, or the session predates the feature).
    step_match: Mapped[Optional[dict]] = mapped_column(JSON)
    # ST-17: user-hidden (a duplicate watch+phone record, a broken-GPS track, a stray
    # activity synced from someone else's device). A hidden row is excluded from every
    # list / aggregate / record / plan-match and stays hidden after the next Garmin sync
    # (upsert_activity never resets it). Kept, not deleted, so a resync can't resurrect it.
    is_hidden: Mapped[bool] = mapped_column(Boolean, default=False)
    # NF-15: the Garmin gear uuid linked to this activity (run-type only, v2 activity->gear
    # link endpoint) — null when nothing's linked or the activity predates this field.
    gear_id: Mapped[Optional[str]] = mapped_column(String(64))
    # NF-24: HR time-in-zone + training effect — {z1_s..z5_s, te_aer, te_anaer}. Before this,
    # the ONLY intensity proxy in the whole app was whole-session avg_hr, which averages
    # 5x1km at zone 5 with its recoveries into a meaningless "zone 3" — so nothing could see
    # the classic amateur mistake of easy runs run too hard. Null for an activity with no HR
    # (and for everything synced before this field existed); every consumer must degrade to
    # silence rather than to zero.
    zones: Mapped[Optional[dict]] = mapped_column(JSON)
    # Where this activity started — deliberately COARSE (three decimals ≈ 110 m, the same
    # precision ``Route.fingerprint`` stores, see app/routes.py), never a track. Its one
    # consumer is the travel-aware weather lookup: the profile city is a home address, and
    # a training camp in the Alps must not get Gdańsk's forecast. Null for an indoor
    # session, a device without GPS, and every activity synced before these columns
    # existed — every consumer falls back to the profile location rather than to zero.
    start_lat: Mapped[Optional[float]] = mapped_column(Float)
    start_lon: Mapped[Optional[float]] = mapped_column(Float)
    # NF-33: which recognised route (see ``Route``) this run belongs to — self-assigned by
    # fingerprint similarity, nullable forever (treadmill runs, GPS-less sessions and every
    # activity stored before this field existed simply have none, and every consumer must
    # then stay silent).
    route_id: Mapped[Optional[int]] = mapped_column(ForeignKey("routes.id"), index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class Route(Base):
    """NF-33: one recognised, repeated route — a *fingerprint*, never a stored track.

    "Is my usual loop faster than a month ago?" was unanswerable because nothing recorded
    WHERE a run happened, so comparisons could only be period-vs-period, contaminated by
    terrain and wind. The fix is not to store the track (the privacy cost of that is a home
    address in every backup) but a compact signature: a coarsened start point, the distance,
    the climb, and the shape of the route as normalised elevation + bearings. Under a
    kilobyte, unreconstructable, and enough to tell two loops apart — including the same loop
    run backwards, which is deliberately a DIFFERENT route because comparing the two would be
    dishonest.

    ``name`` is the user's own label for the cluster ("парк", "робота і назад"); until they
    name it, the route is referred to by number. The fingerprint of the first activity in the
    cluster is the reference every later run is matched against (``app.routes.similar``)."""

    __tablename__ = "routes"
    __table_args__ = (
        Index("ix_routes_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[Optional[str]] = mapped_column(String(80))
    fingerprint: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ReportLog(Base):
    """One row per Claude analysis call — for cost tracking and metrics."""

    __tablename__ = "report_logs"
    # PERF-03 index audit: cost totals + /me history filter user_id, order by created_at.
    __table_args__ = (Index("ix_report_logs_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    # report/deep/morning/ask/activity/plan*/adapt/digest/strength
    kind: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    cached: Mapped[bool] = mapped_column(Boolean, default=False)  # served from dedup cache
    error: Mapped[Optional[str]] = mapped_column(String(512))
    question: Mapped[Optional[str]] = mapped_column(Text)      # the asked question / prompt
    report_text: Mapped[Optional[str]] = mapped_column(Text)  # the delivered report
    # EP-09: how many tool-use round trips /ask's agent loop took (null for every other
    # kind, and for an /ask served from the dedup cache — no fresh round happened).
    tool_rounds: Mapped[Optional[int]] = mapped_column(Integer)


class PersonalRecord(Base):
    """One personal-best milestone (EP-14). We keep the *history* of records, not just
    the current best — each time a category is beaten a new row is inserted, carrying the
    ``previous_value`` it dethroned. ``value`` semantics depend on ``kind``: pace records
    (``fastest_5k`` …) and race predictions (``race_5k`` …) are *lower is better*, the rest
    higher. ``date`` is when the record was achieved (an activity date, the daily-fetch date
    for VO2max/race predictions, or the last-run date of a record week) — the announce gate
    keys off it, so a backfill of old bests dates them in the past and stays silent."""

    __tablename__ = "personal_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    value: Mapped[float] = mapped_column(Float)
    previous_value: Mapped[Optional[float]] = mapped_column(Float)
    # The activity that set the record (DB id), when the record derives from one. Null for
    # week/VO2max/race-prediction records that aren't tied to a single activity.
    activity_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("activities.id"), nullable=True
    )
    date: Mapped[str] = mapped_column(String(10), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class LlmCache(Base):
    """Cross-process Claude dedup cache (PERF-02). Replaces ``claude_cache.json``:
    a module-level dict per process meant the bot and the web app each paid for the
    same Claude call, and whole-file rewrites silently dropped the other process's
    entries. ``key`` is the sha256 hex from ``analysis.service._cache_key`` (and
    siblings) — key semantics unchanged; ``expires_at`` is epoch seconds, purged
    lazily on write (see ``app.db.llm_cache``)."""

    __tablename__ = "llm_cache"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[float] = mapped_column(Float, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class BotState(Base):
    """Generic key/value bot state (e.g. last morning-report date). Replaces the
    old in-memory ``_sent_today`` + ``state.json``.

    ``value`` is ``Text`` (not a short varchar) because EP-02 also stores a pending
    plan-adaptation proposal here (serialized ``PlanOp`` JSON — steps and all)."""

    __tablename__ = "bot_state"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Optional[str]] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class LifestyleLog(Base):
    """NF-28: one evening's self-reported lifestyle facts — beer, late caffeine, a late
    heavy meal, a hard day, travel — as a plain list of tag slugs.

    The correlation engine (NF-02) could only ever correlate what the watch reports, so the
    strongest everyday levers were invisible and the user's most interesting question ("what
    actually wrecks my HRV?") stayed unanswerable on an engine already written and tested.

    Deliberately binary and tiny: no counts, no calories, no macros. The whole risk of any
    diary is entry cost, so the only thing that must survive daily use is a fact you can tap
    once. ``tags`` being an EMPTY list is meaningful data — the "nothing happened" control
    group, without which no association can ever be established; that's why absence of a row
    (never asked / ignored) and a row with no tags are different states and must stay so.

    NF-35 rides the same row: ``energy_level``/``mood``/``irritability`` are the DAYTIME
    self-report (opt-in, separate toggle from the evening tags) — one row per date still,
    since a day only has one of each. All three are ``None`` until the user opts in and
    answers; unlike ``tags``, there is no "empty means nothing happened" convention here —
    an unanswered day is just missing data.

    Unique per (user, date); re-tapping upserts."""

    __tablename__ = "lifestyle_logs"
    __table_args__ = (
        UniqueConstraint("user_id", "date", name="uq_lifestyle_user_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[str] = mapped_column(String(10), index=True)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    note: Mapped[Optional[str]] = mapped_column(String(200))
    # NF-35 daytime check-in: "charged" / "ok" / "tired" (see app.db.lifestyle.ENERGY_ORDER).
    energy_level: Mapped[Optional[str]] = mapped_column(String(16))
    # NF-35: 1..5, low→high (see app.db.lifestyle.MOOD_LABELS).
    mood: Mapped[Optional[int]] = mapped_column(Integer)
    # NF-35: 1..5, low→high (see app.db.lifestyle.IRRITABILITY_LABELS).
    irritability: Mapped[Optional[int]] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class AwayPeriod(Base):
    """NF-34: a stretch of days the athlete told us they are away from normal training —
    with WHAT they'll be doing instead.

    In the data a planned week off and a collapsed week look identical: zero runs, zero
    compliance. Only the athlete knows which one it was, and before this row existed the
    Sunday digest had no way to be told — it scored a deliberate vacation as "ні, відстаєш".
    The morning report seemed to know only by accident (it reads yesterday's report and the
    coach memory, so a mention leaked forward one day at a time).

    ``kind`` + ``note`` are the half that makes it more than a mute switch: lying on a beach,
    a week of trekking and a kite week are three different loads, and the coach reads the
    week completely differently depending on which it was. ``note`` is the athlete's own
    words ("кайт тиждень в Дахабі", "Карпати, ~15 км/день пішки").

    Deliberately NOT modelled as a plan edit: the plan may well be reshaped around the trip
    (that's ``/plan`` + ``apply_plan_ops``), but the *fact of being away* has to outlive any
    one plan and be readable by surfaces that never touch one."""

    __tablename__ = "away_periods"
    __table_args__ = (
        Index("ix_away_user_start", "user_id", "start_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    start_date: Mapped[str] = mapped_column(String(10))
    end_date: Mapped[str] = mapped_column(String(10))
    kind: Mapped[str] = mapped_column(String(16), default="rest")
    note: Mapped[Optional[str]] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class AthleteProfile(Base):
    """EP-18 · the coach's long-term memory of one athlete — the durable qualitative model
    that survives individual reports.

    Every Claude call in the system is otherwise **amnesiac**: context is rebuilt from the
    payload, baselines and a couple of recent reports, so everything qualitative learned over
    a year ("Wednesdays after Tuesday tempos are always bad", "knee complains on downhills,
    not on volume") lived only inside the text of individual reports and did not exist for
    the next call. NF-01 closed the quantitative half (personal metric norms); this is the
    other half.

    ``facts_enc`` is a Fernet-encrypted JSON list of
    ``{id, text, kind, confidence, first_seen, last_confirmed, evidence: [report_log_id]}``.
    Encrypted, not plain: this is the most sensitive text in the database — injuries, work
    pressure, habits — and it is emphatically not "just a cache". ``stoplist_enc`` holds
    statements the user explicitly rejected, so a fact deleted as wrong cannot be
    regenerated next week and quietly come back."""

    __tablename__ = "athlete_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True)
    facts_enc: Mapped[Optional[str]] = mapped_column(Text)
    stoplist_enc: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class JobRun(Base):
    """OPS-04: one row per run of a per-user background-job branch (morning tick + the five
    run_daily jobs), so "did plan_sync run yesterday and how did it end?" is a web read, not
    an ssh+grep. ``status`` is ok/skip/error; ``detail`` is a short reason ("sent" / "outside
    window" / "MFARequired" / a traceback tail ≤512). The 15-min morning tick's routine
    ok/skip results are AGGREGATED into one row per user/day (``count`` = number of ticks,
    ``run_date`` = that local date) so the log isn't flooded — notable outcomes (a report
    actually sent, an MFA gate) and errors get their own rows. Rows older than 30 days are
    purged lazily on write (like llm_cache)."""

    __tablename__ = "job_runs"
    __table_args__ = (
        Index("ix_job_runs_user_started", "user_id", "started_at"),
        Index("ix_job_runs_job_started", "job", "started_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job: Mapped[str] = mapped_column(String(32), index=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(8))          # ok / skip / error
    detail: Mapped[Optional[str]] = mapped_column(String(512))
    count: Mapped[int] = mapped_column(Integer, default=1)  # aggregated tick count
    run_date: Mapped[Optional[str]] = mapped_column(String(10))  # local date of the run
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class TrainingPlan(Base):
    """A generated running training program for a goal. One active plan per user
    (creating a new one archives the previous). Holds the goal/params, the intake
    answers, and Claude's approach summary; the dated sessions live in PlannedWorkout."""

    __tablename__ = "training_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    goal: Mapped[str] = mapped_column(String(32))          # first_5k / faster_5k / ...
    goal_label: Mapped[Optional[str]] = mapped_column(String(128))
    target_date: Mapped[Optional[str]] = mapped_column(String(10))
    start_date: Mapped[Optional[str]] = mapped_column(String(10))
    days_per_week: Mapped[Optional[int]] = mapped_column(Integer)
    intensity: Mapped[Optional[str]] = mapped_column(String(16))   # easy / moderate / hard
    intake: Mapped[Optional[dict]] = mapped_column(JSON)           # the answers given
    summary: Mapped[Optional[str]] = mapped_column(Text)           # Claude's approach overview
    status: Mapped[str] = mapped_column(String(16), default="active")  # active / archived
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class WorkoutStatus:
    """Canonical status values for PlannedWorkout.status — single source of truth used by
    matching.py, plan_sync.py, and the plan templates."""
    PLANNED = "planned"
    DONE = "done"
    PARTIAL = "partial"   # completed but distance off by > DIST_PARTIAL_THRESH
    MISSED = "missed"     # date passed with no matching activity
    SKIPPED = "skipped"   # explicitly skipped by the user (chat op or bot button)


class PlannedWorkout(Base):
    """One dated session of a TrainingPlan. ``description`` carries the free-text
    prescription (what to do + target pace/effort); ``status`` tracks progress."""

    __tablename__ = "planned_workouts"
    # PERF-03 index audit: sessions are read by plan_id ordered/filtered by date.
    __table_args__ = (Index("ix_planned_workouts_plan_date", "plan_id", "date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plan_id: Mapped[Optional[int]] = mapped_column(ForeignKey("training_plans.id"), index=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[str] = mapped_column(String(10), index=True)
    week: Mapped[Optional[int]] = mapped_column(Integer)
    type: Mapped[Optional[str]] = mapped_column(String(16))  # easy/long/tempo/intervals/rest/cross
    dist_km: Mapped[Optional[float]] = mapped_column(Float)
    description: Mapped[Optional[str]] = mapped_column(Text)
    # Structured step breakdown (warmup/run/recovery/cooldown/repeat, pace ranges) — both
    # richer detail and a future Garmin-Connect workout export. See schemas.PlanStep.
    steps: Mapped[Optional[list]] = mapped_column(JSON)
    # Garmin-Connect calendar export: the created workout + schedule ids once this
    # session has been pushed to the watch (null = not pushed). Makes push idempotent
    # and lets edits/archival unschedule what we put there.
    garmin_workout_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    garmin_schedule_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    # A saved Garmin workout to CLONE from (e.g. a strength Day 1/Day 2 template). When
    # set, push creates OUR OWN copy of it and schedules that (like a run) — the user's
    # template is never scheduled or deleted; cleanup removes only our copy.
    garmin_template_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    # Strength exercise swaps to apply when cloning the template on push, e.g.
    # [{"from": "HYPEREXTENSION", "to": "DEADLIFT", "exercise": null, "reps": null,
    # "weight_kg": null}] — set by a chat edit ("заміни гіперекстензію на станову"),
    # validated against app.garmin.exercises. See workout_export.apply_exercise_edits.
    exercise_edits: Mapped[Optional[list]] = mapped_column(JSON)
    # A from-scratch generated strength session (no template to clone): a compact dict
    # {name?, warmup_s?, blocks:[{reps(sets), rest_s?, exercises:[{category, exercise?,
    # reps?, weight_kg?}]}]} produced by the LLM (categories validated against the Garmin
    # catalog). On push, workout_export.build_strength_workout turns it into a native
    # strength workout DTO — no Day 1/2 clone needed. Takes precedence over
    # garmin_template_id when both are set.
    strength_plan: Mapped[Optional[dict]] = mapped_column(JSON)
    # Display-only cache of a CLONED template's contents, snapshotted at plan-build time
    # ({name?, exercises:[{category, exercise?, reps?}]}) so /plan renders the exercise
    # accordion from the DB instead of re-fetching the Garmin template on every load.
    # Not used on push (the real template is cloned live). Null for run/from-scratch days.
    strength_snapshot: Mapped[Optional[dict]] = mapped_column(JSON)
    # Plan/actual matching: the ActivityRecord (by DB id) that satisfied this session, set
    # by matching.match_activities. Null until matched. See WorkoutStatus for status values.
    completed_activity_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("activities.id"), nullable=True
    )
    # Snapshot of the match at the time it was made: distances, pace comparison.
    # {dist_delta_km, actual_dist_km, activity_date, actual_pace_minkm?, plan_pace_minkm?}
    match_info: Mapped[Optional[dict]] = mapped_column(JSON)

    status: Mapped[str] = mapped_column(String(16), default="planned")  # see WorkoutStatus
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class Supplement(Base):
    """A user-entered supplement/vitamin the user currently takes (or used to) — the
    "Аналізи" tab's supplement list. Feeds ``run_supplement_advice`` (which lab markers
    are worth tracking given what's being taken, and how often) — the advice text itself
    isn't stored here (it can be regenerated any time the list changes); it rides on the
    normal ``ReportLog(kind="supplements")`` audit trail, like every other narration, and
    is read back via ``repository.get_last_report_of_kind``. ``is_active`` (not a delete)
    keeps a stopped supplement in view for history without it counting toward advice."""

    __tablename__ = "supplements"
    __table_args__ = (Index("ix_supplements_user_active", "user_id", "is_active"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(128))            # e.g. "Вітамін D3"
    dosage: Mapped[Optional[str]] = mapped_column(String(64))     # free text, e.g. "5000 МО"
    frequency: Mapped[Optional[str]] = mapped_column(String(64))  # free text, e.g. "щодня"
    started_date: Mapped[Optional[str]] = mapped_column(String(10))
    notes: Mapped[Optional[str]] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class HealthCheckup(Base):
    """A user-entered medical checkup/lab-test record (the "Аналізи" tab) — a place to
    log a blood panel, a doctor visit, or any periodic checkup, with its individual
    values, an on-demand Claude interpretation, and a reminder for the next one.
    ``results`` is a compact list of ``{name, value, unit, ref_range}`` dicts (mirrors
    the JSON-breakdown pattern used by ``PlannedWorkout.steps``/``strength_plan``
    elsewhere) rather than a child table — there is no need to query into individual
    values, only to display/narrate them. ``next_due_date`` (optional) is what
    ``bot.jobs`` reads to nudge about an upcoming/overdue checkup (see
    ``app.checkup_reminders``); ``analysis`` is Claude's narration over ``results``/
    ``notes`` (+ recent same-category history), populated on request via
    ``run_checkup_analysis`` — never automatic, since it's a real (cheap) API call."""

    __tablename__ = "health_checkups"
    __table_args__ = (Index("ix_health_checkups_user_date", "user_id", "date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[str] = mapped_column(String(10))            # when the checkup was done
    title: Mapped[str] = mapped_column(String(128))          # e.g. "Загальний аналіз крові"
    category: Mapped[Optional[str]] = mapped_column(String(64))  # free-text tag
    results: Mapped[Optional[list]] = mapped_column(JSON)     # [{name, value, unit, ref_range}]
    notes: Mapped[Optional[str]] = mapped_column(Text)
    next_due_date: Mapped[Optional[str]] = mapped_column(String(10))  # reminder hook (bot/jobs.py)
    # Claude's interpretation of `results`/`notes` (on-demand, see run_checkup_analysis) —
    # out-of-range flags + trend vs prior same-category checkups. Null until requested.
    analysis: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class CheckupAttachment(Base):
    """The original photo/PDF a ``HealthCheckup`` was parsed from (the checkup-upload
    OCR flow), kept so the user can pull up the source document later — e.g. to
    double-check a value Claude may have misread. Stored as a DB blob rather than on
    disk: this app's only backup story (``scripts/backup_db.py``) is a SQLite
    ``VACUUM INTO``, so a blob column rides along for free instead of needing a second,
    separately-backed-up directory. A multi-file upload batch attaches EVERY file in
    that batch to EVERY checkup the batch produced — Claude's output doesn't say which
    input file(s) informed which output object, so per-file attribution isn't
    recoverable; the common case (one report's pages -> one checkup) still gets
    exactly the right files, and a batch split across several documents just shows a
    few extra."""

    __tablename__ = "checkup_attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    checkup_id: Mapped[int] = mapped_column(ForeignKey("health_checkups.id"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(64))
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class OAuthClient(Base):
    """An OAuth client registered against the remote MCP server (NF-08 http transport).

    Written by RFC 7591 Dynamic Client Registration — Claude registers itself the first
    time a user adds the connector, so there is no client id to copy by hand. The whole
    ``OAuthClientInformationFull`` document is kept as one Fernet-encrypted JSON blob in
    ``data_enc`` rather than as columns: it carries the client *secret*, which the SDK
    compares in plaintext, and its shape is the SDK's to change, not ours.

    Registration is capped (``MCP_OAUTH_MAX_CLIENTS``) — DCR is by design an unauthenticated
    write endpoint, and without a ceiling it is an open row factory."""

    __tablename__ = "oauth_clients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    data_enc: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class OAuthGrant(Base):
    """One issued OAuth artifact: a pending authorization request, an authorization code,
    an access token or a refresh token (``kind``).

    **Secrets are stored hashed, never in the clear** (``token_hash`` = SHA-256 of the
    value we handed out). Lookup is always by exact value, so hashing costs nothing and a
    leaked database copy yields no usable token. This is the one thing that must not be
    "simplified" later.

    ``user_id`` is the resource owner the grant speaks for — it rides through code →
    access token as the OAuth ``subject`` and is what scopes every MCP tool call. A
    ``pending`` row has no user yet: it is the parked authorization request, waiting for
    someone to actually log in on the consent page.

    ``data`` holds the per-kind extras (PKCE challenge, redirect URI, state, resource
    indicator) — they differ per kind and none of them is queried."""

    __tablename__ = "oauth_grants"
    __table_args__ = (Index("ix_oauth_grants_kind_expires", "kind", "expires_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)  # pending|code|access|refresh
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    client_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    scopes: Mapped[Optional[dict]] = mapped_column(JSON)   # list[str]
    expires_at: Mapped[float] = mapped_column(Float)        # epoch seconds
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    data: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

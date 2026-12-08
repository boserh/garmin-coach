"""Telegram command handlers + the user lookup and error handler.

Business logic lives in the shared core (app.garmin.service / app.analysis.service);
handlers only orchestrate fetch → analyze → reply, each within a DB session and the
matched user's runtime context (their Garmin provider + Claude key). The bot is one
global identity; a chat is authorised by mapping its chat_id to a registered user.
"""
import datetime as dt
import functools
import json
import logging
import time
from types import SimpleNamespace
from typing import List, Optional
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Conflict, NetworkError, TimedOut
from telegram.ext import ContextTypes

from app import away as away_mod
from app import deploy as deploy_ops
from app import onboarding, planschedule, records, subjective, weather
from app import returntorun as returntorun_mod
from app.analysis import delivery
from app.analysis.service import (
    AnalystError,
    run_activity_analysis,
    run_analysis,
    run_ask,
    run_plan_edit,
    run_plan_extension,
    run_plan_rebuild,
    schedule_proposal,
)
from app.core import tglink
from app.core.config import settings
from app.core.tz import user_today
from app.db import away as away_db
from app.db import users
from app.db.base import async_session_maker
from app.db.models import User
from app.garmin import plan_sync, repository, service
from app.garmin.mfa import MFARequired
from app.garmin.providers import GarminAuthFailed
from app.garmin.runtime import user_runtime
from app.garmin.schemas import PlanOp

logger = logging.getLogger("bot")

TZ = ZoneInfo("Europe/Warsaw")

# bot_state key for a pending adaptive-plan proposal (EP-02) — stored per-user, not
# context.user_data, because the proposal can originate from a job (no chat context).
PENDING_ADAPT_KEY = "pending_adapt"

# bot_state key: date (ISO) until which the open-ended-plan extend nudge stays quiet after
# an explicit ❌ (set by plan_extend_callback, read by the morning nudge). "" = not snoozed.
PLAN_EXTEND_SNOOZE_KEY = "extend_snooze"

# NF-18: date (ISO) the auto-sickness question was last asked (or answered ❌) — set by both
# the morning hook (bot.jobs._sickness_check_for_user) and sickness_callback, read by the
# hook as its settings.SICKNESS_GUARD_DAYS snooze.
SICKNESS_WARNED_KEY = "sickness_warned"

# ST-23: every unconfirmed proposal says the dialogue is open — a plain text message
# while it stands is routed back into the edit engine as a follow-up (plan_followup).
PROPOSAL_HINT = "\n\n💬 Питання чи корекція? Просто напиши повідомленням."

_REPORT_Q = "Оціни відновлення і дай пораду до наступної запланованої пробіжки."
_DEEP_Q = "Глибокий розбір сну, HRV і навантаження за два тижні."
# A chat we can't map to an account. The old text ("додай цей chat_id у налаштуваннях")
# assumed the person already had a web account open in front of them and knew what a chat
# id was; both replies now name the actual first step and the one-tap way to do it.
_NOT_REGISTERED = (
    "Цей чат ще не підключено до акаунта.\n\n"
    "Зареєструйся у веб-застосунку, увійди — і на сторінці «Підключення» натисни "
    "«Підключити Telegram». Кнопка відкриє цей чат і зв'яже його сама, chat ID "
    "переписувати не треба.\n\n/start — коротко про порядок дій."
)
START_UNLINKED = (
    "👋 Bihun — персональний тренер поверх Garmin Connect: читає сон, HRV, стрес і "
    "тренування й розбирає їх через Claude.\n\n"
    "Щоб він запрацював, потрібен акаунт у веб-застосунку — там зберігаються твої "
    "креденшели Garmin і твій ключ Claude:\n"
    "1. зареєструйся й дочекайся підтвердження адміністратором;\n"
    "2. увійди — відкриється сторінка «Підключення» з трьома кроками;\n"
    "3. на кроці Telegram натисни кнопку — вона поверне тебе сюди вже підключеним.\n\n"
    "/help — що вміє бот."
)
MFA_REQUIRED_MSG = (
    "🔐 Garmin просить код підтвердження (MFA). Заверши вхід у Налаштуваннях "
    "веб-кабінету — там з'явиться поле для коду."
)
GARMIN_RATE_LIMITED_MSG = (
    "🚦 Garmin тимчасово заблокував запити (забагато звернень). Пробую рідше — "
    "нічого робити не потрібно, дані підтягнуться пізніше."
)
GARMIN_AUTH_INVALID_MSG = (
    "🔑 Garmin не приймає збережені email/пароль. Онови їх у Налаштуваннях "
    "веб-кабінету — синк відновиться сам, щойно збережеш робочі креди."
)

HELP_TEXT = (
    "🤖 Команди бота:\n\n"
    "📋 Звіти та аналіз\n"
    "/report — звіт відновлення за 7 днів (Sonnet)\n"
    "/deep <питання> — глибокий аналіз сну/HRV/навантаження (Opus), "
    "напр. /deep вплив вело на HRV\n"
    "/ask <питання> — питання по всій твоїй історії тренувань і відновлення, "
    "напр. /ask коли я востаннє біг швидше 5:00/км\n"
    "/compare [тижнів] — порівняння з собою рік тому\n"
    "/compare route — повтори того самого кола (GAP-темп, без витрат на LLM)\n"
    "/wrapped [рік|квартал] — святковий підсумок сезону (Opus)\n"
    "/insights — що на тебе насправді впливає (кореляції сну/HRV/стресу)\n\n"
    "🏃 Активності\n"
    "/activities — останні активності\n"
    "/activity <id> [force] — розбір активності (force — перегенерувати платно)\n"
    "/checkin [rpe] [нотатка] — оцінити останнє тренування (RPE + чи боліло)\n"
    "/pain [зона] — болить: покроковий протокол повернення до бігу (без витрат на LLM)\n"
    "/resync [дата [дата]] — пересинкувати дані з Garmin (без аргументів — вчора+сьогодні)\n"
    "/hide <id> [show] — приховати активність (дубль/битий трек); show — повернути\n"
    "/records — особисті рекорди\n"
    "/costs [YYYY-MM] — витрати на Claude за місяць\n"
    "/gear — спорядження (кросівки) з пробігом\n\n"
    "🩺 Здоров'я\n"
    "/risk — травматичний радар (сигнали перевантаження)\n"
    "/whatif — а що, якщо: +1 сесія / старт +3 тижні / пропуск 7д (рахує, без витрат)\n"
    "/health — алерти відновлення (HRV, сон, стрес)\n"
    "/checkups — останні аналізи/чекапи + найближчі заплановані "
    "(додавати — у застосунку, вкладка «Аналізи»)\n\n"
    "🗓 План\n"
    "/plan — переглянути програму\n"
    "/plan <текст> — змінити програму, напр. /plan додай біг сьогодні\n"
    "   ↳ поки пропозиція не підтверджена — просто напиши питання чи корекцію\n"
    "/sick [днів] — захворів/у подорожі: перебудувати найближчий блок плану\n"
    "/away [дати] [що робитиму] — відпустка/поїздка: напр. /away 16.08-24.08 кайт "
    "(тренер не рахуватиме ці дні за зрив плану)\n"
    "/goal — кількісний прогрес до цілі (прогноз Garmin + тренд)\n"
    "/race — race pack: пейсинг/харчування/чекліст до цільового старту (Opus)\n"
    "/log [вчора|дата] <що було> — вечірні побутові факти (алкоголь/кава/стрес/...), "
    "напр. /log вчора пиво\n"
    "/mood — денний чек-ін заряду/настрою/роздратованості "
    "(треба спершу увімкнути в /settings, вимкнено за замовчуванням)\n\n"
    "/start — підключити цей чат до акаунта (або перевірити, що ще не налаштовано)\n"
    "/help — цей список"
)


async def _resolve_user(update: Update, session) -> "User | None":
    """Map the incoming chat to a registered user, or reply and return None."""
    chat = update.effective_chat
    if chat is None:
        return None
    user = await users.get_by_chat_id(session, chat.id)
    if user is None or not (user.is_active and user.is_approved):
        logger.warning(f"DENIED chat_id={chat.id}")
        if update.message:
            await update.message.reply_text(_NOT_REGISTERED)
        return None
    return user


async def _resolve_target_user(update: Update, session, token: str) -> "User | None":
    """Admin-bot only: resolve a ``/test_morning <id_or_email>`` argument to any user
    (not just the caller). Numeric token → users.id, else → email. Replies + returns
    None on not-found so the caller can bail the same way as ``_resolve_user``."""
    user = None
    if token.isdigit():
        user = await session.get(User, int(token))
    else:
        user = await users.get_by_email(session, token)
    if user is None:
        await update.message.reply_text(f"🧪 Юзера '{token}' не знайдено.")
        return None
    return user


def bot_command(_func=None, *, creds: Optional[str] = None):
    """Wrap a Telegram command handler with the shared preamble (A3): open a DB session,
    resolve the caller to a registered user (``_resolve_user`` replies + the wrapper returns
    on an unknown/inactive chat), and invoke the handler as ``func(update, ctx, session,
    user)``. With ``creds="load"`` it also decrypts the user's credentials
    (``load_credentials`` — pure DB, no Garmin/MFA) and passes them as a fifth argument.

    The handler body runs inside the session context — a reply therefore fires with the
    session still open, which is benign for the single-process SQLite bot and avoids
    detached-instance access on ORM rows the body reads after its fetch. Handlers that need a
    bound Garmin runtime (``report``/``deep``/``activity``/``_plan_edit``) keep their explicit
    ``async with user_runtime`` and are deliberately NOT decorated: user_runtime's
    persist-token-on-exit commit makes a generic wrapper subtle enough to keep at the call
    site. ``@bot_command`` and ``@bot_command(creds=...)`` are both supported."""
    def decorator(func):
        @functools.wraps(func)
        async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
            async with async_session_maker() as session:
                user = await _resolve_user(update, session)
                if user is None:
                    return
                if creds == "load":
                    from app.garmin.credentials import load_credentials
                    return await func(update, ctx, session, user, load_credentials(user))
                return await func(update, ctx, session, user)
        return wrapper

    return decorator(_func) if _func is not None else decorator


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/help — static list of commands. No DB/user lookup: useful even before registration."""
    logger.info("CMD /help")
    await update.message.reply_text(HELP_TEXT)


def _setup_tail(user: "User") -> str:
    """What this account still owes, appended to a linking reply. Sending someone away
    with "готово" when there's no Claude key yet just moves the confusion one step on."""
    missing = onboarding.missing_labels(onboarding.build_steps(
        has_garmin=user.has_garmin_setup,
        garmin_invalid=user.garmin_creds_invalid,
        has_anthropic=bool(user.anthropic_key_enc),
        has_telegram=user.telegram_chat_id is not None,
    ))
    if not missing:
        return ("\n\nВсе налаштовано. Напиши /report — зроблю звіт зараз, "
                "або чекай на ранковий.")
    return ("\n\nЩе лишилось у вебі: " + ", ".join(missing)
            + ".\nВідкрий сторінку «Підключення» — там покроково.")


async def start_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/start [token] — the Telegram half of web account linking (see app.core.tglink).

    Deliberately NOT wrapped in ``@bot_command``: this is the one command whose whole job
    is to run for a chat that ``_resolve_user`` would reject, and the token is what
    authorises it — it's signed with APP_SECRET_KEY and can only have come from a logged-in
    session on /onboarding or /settings.

    A bare /start (someone found the bot before the web) explains the actual order of
    operations instead of the old flat "тебе не зареєстровано".
    """
    chat = update.effective_chat
    token = (ctx.args or [""])[0] if ctx.args else ""
    logger.info(f"CMD /start chat_id={chat.id if chat else '?'} token={'yes' if token else 'no'}")

    async with async_session_maker() as session:
        if not token:
            known = await users.get_by_chat_id(session, chat.id) if chat else None
            if known is not None and known.is_active and known.is_approved:
                await update.message.reply_text(
                    f"Цей чат уже підключено до акаунта {known.email}." + _setup_tail(known))
            else:
                await update.message.reply_text(START_UNLINKED)
            return

        user_id = tglink.parse_token(token)
        if user_id is None:
            await update.message.reply_text(
                "🔗 Посилання недійсне або протухло (діє добу).\n"
                "Відкрий у вебі сторінку «Підключення» ще раз і натисни кнопку — "
                "вона згенерує свіже.")
            return

        user = await session.get(User, user_id)
        if user is None:
            await update.message.reply_text("🔗 Акаунта з цього посилання вже не існує.")
            return
        if not (user.is_active and user.is_approved):
            await update.message.reply_text(
                "🔗 Акаунт ще не підтверджено адміністратором (або деактивовано) — "
                "підключимо, щойно доступ відкриють.")
            return

        # telegram_chat_id is UNIQUE: hand the chat over rather than blowing up on the
        # constraint. Someone re-linking their own chat to a second account, or a shared
        # phone, is a normal thing to do — and both sides of this swap were proved:
        # the token proves the web account, the incoming update proves the chat.
        previous = await users.get_by_chat_id(session, chat.id)
        if previous is not None and previous.id != user.id:
            previous.telegram_chat_id = None
            logger.info(f"TG relink chat_id={chat.id} {previous.id} → {user.id}")
        user.telegram_chat_id = chat.id
        await session.commit()
        logger.info(f"TG linked user={user.id} chat_id={chat.id}")

        await update.message.reply_text(
            f"✅ Підключено до акаунта {user.email}.\n"
            "Сюди приходитимуть ранковий звіт, питання про самопочуття після пробіжки "
            "й пропозиції змінити план." + _setup_tail(user))


async def report(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    logger.info("CMD /report")
    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        await update.message.reply_text("Тягну дані з Garmin...")
        async with user_runtime(session, user) as creds:
            payload, _ = await service.build_payload_cached(
                session, user.id, days=7, activity_limit=20
            )
            try:
                result = await delivery.build_report(
                    session, user, payload, question=_REPORT_Q,
                    kind="report", api_key=creds.anthropic_key,
                    weather=await weather.forecast_for_user(session, user),
                )
                note = "" if result.synced_today else delivery.STALE_NOTE + "\n\n"
                text = result.text
            except AnalystError as e:
                logger.error(f"ANALYST {e}")
                note, text = "", str(e)
    await update.message.reply_text(note + text)


async def deep(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    question = " ".join(ctx.args) or _DEEP_Q
    logger.info(f"CMD /deep {question[:60]}")
    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        await update.message.reply_text("Думаю глибше...")
        async with user_runtime(session, user) as creds:
            payload, _ = await service.build_payload_cached(
                session, user.id, days=14, activity_limit=30
            )
            try:
                text = await run_analysis(
                    session, payload, user_id=user.id, question=question,
                    deep=True, kind="deep", api_key=creds.anthropic_key,
                    today=user_today(user),
                )
            except AnalystError as e:
                logger.error(f"ANALYST {e}")
                text = str(e)
    await update.message.reply_text(text)


async def ask(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/ask <питання> — EP-09: a bounded tool-use agent over the full stored history.
    Pure DB read + Claude calls; no Garmin fetch, so load_credentials (not user_runtime)
    is enough, like /compare.

    When the athlete asks for a change rather than about one («поміняй сьогоднішнє»), the
    agent hands it on (``propose_plan_change``): its answer goes out first, then the
    request runs through ``_plan_edit`` — the same proposal + ✅/❌ as ``/plan <текст>``."""
    question = " ".join(ctx.args).strip()
    if not question:
        await update.message.reply_text(
            "Напиши питання після команди, напр.:\n/ask чи варто завтра бігти інтервали?"
        )
        return
    logger.info(f"CMD /ask {question[:60]}")
    await _ask_question(update, ctx, question)


async def _ask_question(update: Update, ctx: ContextTypes.DEFAULT_TYPE, question: str):
    """The body of ``/ask`` — shared with plain (non-command) text, which the bot treats
    as an ``/ask`` when no plan proposal is waiting for a follow-up."""
    from app.garmin.credentials import load_credentials

    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        await update.message.reply_text("Шукаю у твоїй історії...")
        creds = load_credentials(user)
        handed: list = []
        try:
            text = await run_ask(
                session, question, user_id=user.id, api_key=creds.anthropic_key,
                on_plan_change=handed.append,
            )
        except AnalystError as e:
            logger.error(f"ANALYST {e}")
            text = str(e)
    await update.message.reply_text(text)
    if handed:
        await _plan_edit(update, ctx, handed[-1])


@bot_command
async def activities(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    logger.info("CMD /activities")
    rows = await repository.list_activities(session, user.id, n=5)
    if not rows:
        await update.message.reply_text(
            "Немає збережених активностей. Зроби /report, щоб синканути дані."
        )
        return
    lines = ["Останні активності:"]
    for a in rows:
        parts = [a["type"] or "активність"]
        if a["dist_km"]:
            parts.append(f"{a['dist_km']:.1f} км")
        if a["dur_min"]:
            parts.append(f"{a['dur_min']:.0f} хв")
        if a["avg_hr"]:
            parts.append(f"♥{a['avg_hr']}")
        lines.append(f"#{a['id']}  {a['date']}  {' · '.join(parts)}")
    lines.append("\nРозбір: /activity <id>")
    await update.message.reply_text("\n".join(lines))


@bot_command
async def records_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/records — the user's current personal bests (EP-14). Pure DB read, no LLM/Garmin."""
    logger.info("CMD /records")
    rows = await repository.current_records(session, user.id)
    if not rows:
        await update.message.reply_text(
            "Поки без рекордів 🏅 Вони зʼявляться, коли назбирається історія пробіжок — "
            "найшвидші 5/10 км, найдовший біг, найоб'ємніший тиждень, новий VO2max."
        )
        return
    order = {k: i for i, k in enumerate(records.DISPLAY_ORDER)}
    # NF-27: the strength kinds are dynamic (one e1RM per lift), so they can't live in
    # DISPLAY_ORDER — they sort after the running ones, in their own block.
    run_rows = [r for r in rows if r.kind in order]
    lift_rows = [r for r in rows if r.kind not in order]
    run_rows.sort(key=lambda r: order[r.kind])
    lift_rows.sort(key=lambda r: r.kind)
    lines = ["🏅 Твої особисті рекорди:"]
    lines += [records.format_record_line(r, with_prev=False) + f"  ({r.date})"
              for r in run_rows]
    if lift_rows:
        lines.append("")
        lines.append("🏋️ Силова:")
        lines += [records.format_record_line(r, with_prev=False) + f"  ({r.date})"
                  for r in lift_rows]
        # Epley is a formula, not a measurement — say so once rather than putting an
        # estimated lift next to a measured running PB as if they were the same kind of number.
        lines.append("≈1ПМ — оцінка за формулою з реальних сетів, дивись на тренд.")
    lines.append("\nРахуємо по цілих пробіжках (не відрізках всередині довшого бігу).")
    await update.message.reply_text("\n".join(lines))


_COST_KIND_UK = {
    "report": "щоденний звіт", "morning": "ранковий звіт", "deep": "глибокий аналіз",
    "ask": "/ask", "activity": "активність", "plan": "план", "digest": "дайджест",
    "compare": "порівняння", "wrapped": "wrapped", "insights": "інсайти",
    "injury": "травма-радар", "health": "health-алерт", "weather": "погода",
    "sick": "sick", "strength": "силова",
}


def _parse_month_arg(arg: Optional[str], tz) -> "tuple | None":
    """``arg`` is ``YYYY-MM`` or empty (→ the current month in ``tz``). ``None`` on
    garbage input, so the caller can show a format hint instead of guessing."""
    if not arg:
        now = dt.datetime.now(tz)
        return now.year, now.month
    try:
        d = dt.datetime.strptime(arg, "%Y-%m")
    except ValueError:
        return None
    return d.year, d.month


def _month_bounds_utc(year: int, month: int, tz) -> "tuple[dt.datetime, dt.datetime]":
    """[start, end) of the calendar month in ``tz``, converted to UTC for the query."""
    start_local = dt.datetime(year, month, 1, tzinfo=tz)
    if month == 12:
        end_local = dt.datetime(year + 1, 1, 1, tzinfo=tz)
    else:
        end_local = dt.datetime(year, month + 1, 1, tzinfo=tz)
    return start_local.astimezone(dt.timezone.utc), end_local.astimezone(dt.timezone.utc)


def _format_budget_line(budget_status: Optional[dict]) -> Optional[str]:
    """OPS-11: one line of "spent / ceiling / projected", so ``/costs`` answers "how close
    am I to the breaker" and not only "what did I spend". Returns None when no ceiling is
    configured (all limits 0) — there's nothing to be close to."""
    if not budget_status or budget_status["month_limit"] <= 0:
        return None
    icon = "🛑" if budget_status["blocked"] else ("⚠️" if budget_status["warn"] else "✅")
    return (f"{icon} Ліміт: ${budget_status['month_usd']:.2f} / "
            f"${budget_status['month_limit']:.2f} ({budget_status['pct']:.0f}%), "
            f"прогноз ${budget_status['projected_month_usd']:.2f}")


def _format_costs(agg: dict, year: int, month: int,
                  budget_status: Optional[dict] = None) -> str:
    label = f"{year}-{month:02d}"
    budget_line = _format_budget_line(budget_status)
    if agg["calls"] == 0:
        head = f"💰 Витрати за {label}: викликів не було."
        return f"{head}\n{budget_line}" if budget_line else head
    lines = [f"💰 Витрати за {label}: ${agg['total_usd']:.2f}",
             f"Викликів: {agg['calls']} (з кешу: {agg['cached']})"]
    if budget_line:
        lines.append(budget_line)
    if agg["by_kind"]:
        lines.append("")
        lines.append("По типах:")
        for kind, b in sorted(agg["by_kind"].items(), key=lambda kv: kv[1]["cost"], reverse=True):
            lines.append(f"• {_COST_KIND_UK.get(kind, kind)}: ${b['cost']:.2f} ({b['calls']})")
    if agg["top3"]:
        lines.append("")
        lines.append("Найдорожчі виклики:")
        for t in agg["top3"]:
            label = _COST_KIND_UK.get(t["kind"], t["kind"])
            lines.append(f"• {t['date']} {label}: ${t['cost']:.4f}")
    return "\n".join(lines)


@bot_command
async def costs_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/costs [YYYY-MM] — this month's (or a named month's) Claude spend (ST-12): total $,
    breakdown by kind, call count, cache-hit share, top-3 priciest calls. Pure DB read
    (`repository.costs_for_month`), no Garmin/Claude — like /records and /compare."""
    from bot.jobs import user_tz

    arg = ctx.args[0] if ctx.args else None
    logger.info(f"CMD /costs {arg or ''}")
    tz = user_tz(user)
    parsed = _parse_month_arg(arg, tz)
    if parsed is None:
        await update.message.reply_text(
            "Невірний формат місяця. Приклад: /costs 2026-06 (без аргументу — поточний)."
        )
        return
    year, month = parsed
    start, end = _month_bounds_utc(year, month, tz)
    agg = await repository.costs_for_month(session, user.id, start, end)
    # The ceiling line only makes sense for the *current* month — a past month's spend can't
    # be compared against a limit that no longer applies to it.
    now = dt.datetime.now(tz)
    budget_status = None
    if (year, month) == (now.year, now.month):
        from app.analysis import budget as budget_mod
        budget_status = budget_mod.status(await budget_mod.spend_totals(session, user.id))
    await update.message.reply_text(_format_costs(agg, year, month, budget_status))


@bot_command
async def goal_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/goal — quantified progress toward the active plan's target (NF-10): Garmin's own
    race-time-prediction trend (or VO2max for the open-ended goal), projected forward.
    Pure DB read, zero Claude calls in the minimal version — no Garmin fetch, no MFA risk."""
    from app import efficiency as eff_mod
    from app import goal as goal_mod

    logger.info("CMD /goal")
    blocks = []
    plan = await repository.get_active_plan(session, user.id)
    if plan is not None:
        metric_key, label, higher_better = goal_mod.metric_for_goal(plan.goal)
        history = await repository.read_fitness_history(session, user.id)
        proj = goal_mod.project(
            history, metric_key=metric_key, higher_better=higher_better,
            target_date=plan.target_date,
            target_s=(plan.intake or {}).get("target_time_s"),   # NF-17: quantified verdict
        )
        if proj is not None:
            blocks.append(goal_mod.summary(proj, label=label))

    # NF-19: aerobic-efficiency trend (pace@HR, GAP-honest) — independent of any plan.
    runs = await repository.runs_for_efficiency(session, user.id)
    eff_block = eff_mod.summary(eff_mod.build_trend(runs))
    if eff_block:
        blocks.append(eff_block)

    # NF-26: the smoothed weight trend (+ where it lands on race day) — descriptive only.
    from app import bodyweight
    from app.analysis.reports import build_body_weight_trend
    weight = await build_body_weight_trend(session, user_id=user.id, today=user_today(user))
    if weight:
        blocks.append(bodyweight.summary(weight))

    if not blocks:
        if plan is None:
            await update.message.reply_text(
                "Спершу створи план на /plan для прогресу до цілі. Тренд аеробної "
                "ефективності зʼявиться, коли назбирається кілька тижнів легких бігів."
            )
        else:
            await update.message.reply_text(
                "Замало даних для тренду — потрібно кілька тижнів історії з прогнозами "
                "Garmin (race predictions / VO2max) або легких бігів. Повернись пізніше."
            )
        return
    await update.message.reply_text("\n\n".join(blocks))


@bot_command(creds="load")
async def race_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user, creds):
    """/race — a pre-race pack: pacing/fueling/checklist synthesis for the active plan's
    target race (EP-05). Pure DB read + one Opus call; no Garmin fetch, so no MFA risk.

    ``/race done [activity_id]`` (NF-23) instead produces the POST-race debrief for a race the
    automatic T+1 stage missed (no plan, a race run off-plan, a late watch sync)."""
    from app import race as race_mod
    from app.analysis.service import run_race_plan

    if ctx.args and ctx.args[0].lower() in ("done", "готово", "фініш"):
        await _race_debrief_cmd(update, session, user, creds, ctx.args[1:])
        return

    logger.info("CMD /race")
    plan = await repository.get_active_plan(session, user.id)
    if not race_mod.has_target(plan):
        await update.message.reply_text(
            "Немає активного плану з цільовим стартом (дата + дистанція) — "
            "race pack рахується лише під конкретний забіг. Постав ціль на /plan."
        )
        return
    await update.message.reply_text("Складаю race pack…")
    try:
        text = await run_race_plan(session, user_id=user.id, api_key=creds.anthropic_key)
    except AnalystError as e:
        logger.error(f"ANALYST {e}")
        await update.message.reply_text(str(e))
        return
    if not text:
        await update.message.reply_text(
            "Немає активного плану з цільовим стартом (дата + дистанція)."
        )
        return
    days_left = race_mod.days_to_target(plan.target_date)
    left = f"за {days_left} дн." if days_left and days_left > 0 else "уже скоро"
    header = f"🏁 Race pack — {plan.goal_label or plan.goal} ({left}):\n\n"
    await update.message.reply_text(header + text)


async def _race_debrief_cmd(update: Update, session, user, creds, args) -> None:
    """NF-23 ``/race done [activity_id]``: the manual entry point to the post-race debrief.

    Exists because the automatic T+1 stage only fires for a race that was IN a plan — a race
    run off-plan, or one whose plan was archived, would otherwise never get a debrief. Exactly
    one Claude call, and a repeat on the same activity is a dedup-cache hit (the id is in the
    key), so pressing it twice costs nothing."""
    from app.analysis.service import run_race_debrief

    logger.info("CMD /race done")
    activity = None
    if args:
        try:
            activity_id = int(args[0])
        except ValueError:
            await update.message.reply_text("Вкажи id активності: /race done 12345678")
            return
        activity = await repository.get_activity_by_garmin_id(session, user.id, activity_id)
        if activity is None:
            activity = await repository.get_activity(session, user.id, activity_id)
    else:
        plan = await repository.get_active_plan(session, user.id)
        if plan is not None:
            from bot import jobs as jobs_mod
            activity = await jobs_mod.find_race_activity(session, user, plan)
    if activity is None:
        await update.message.reply_text(
            "Не знайшов забіг. Виклич /activities, візьми id старту й повтори: "
            "/race done <id>."
        )
        return
    await update.message.reply_text("Розбираю старт…")
    plan = await repository.get_active_plan(session, user.id)
    try:
        text = await run_race_debrief(
            session, user_id=user.id, activity=activity, plan=plan,
            api_key=creds.anthropic_key)
    except AnalystError as e:
        logger.error(f"ANALYST {e}")
        await update.message.reply_text(str(e))
        return
    await update.message.reply_text("🏁 Розбір твого старту:\n\n" + text)


@bot_command
async def gear_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/gear — this user's tracked gear (shoes/equipment) with mileage + last-used date
    (NF-15). Pure DB read of the roster the daily plan_sync_job last refreshed — no live
    Garmin fetch here, so it's instant."""
    from app import gear as gear_mod

    logger.info("CMD /gear")
    raw = await repository.get_state(session, user.id, gear_mod.STATE_KEY)
    pairs = json.loads(raw) if raw else []
    if not pairs:
        await update.message.reply_text(
            "Ще немає даних про спорядження — з'являться після наступного щоденного "
            "синку (або в Garmin Connect не ведеться gear на пробіжки)."
        )
        return
    lines = [gear_mod.summary_line(p) for p in pairs]
    text = "👟 Твоє спорядження:\n\n" + "\n".join(lines)
    note = gear_mod.dominance_note(pairs)
    if note:
        text += "\n\n" + note
    await update.message.reply_text(text)


@bot_command
async def checkups_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/checkups — the 5 most recent health checkups (the "Аналізи" tab), plus any
    upcoming/overdue next_due_date. Pure DB read, no Garmin/Claude — mirrors /records
    and /gear. Adding/editing entries stays web-only (a structured lab-values form
    doesn't fit a chat message)."""
    from app.db import checkups as checkups_db

    logger.info("CMD /checkups")
    rows = await checkups_db.list_checkups(session, user.id)
    if not rows:
        await update.message.reply_text(
            "Ще немає жодного запису — додай перший аналіз у застосунку, вкладка «Аналізи»."
        )
        return
    lines = ["🔬 Останні аналізи:"]
    for c in rows[:5]:
        n = f" ({len(c.results)} показ.)" if c.results else ""
        lines.append(f"• {c.date} — {c.title}{n}")
    due = [c for c in rows if c.next_due_date]
    due.sort(key=lambda c: c.next_due_date)
    upcoming = due[:3]
    if upcoming:
        lines.append("\nНаступні чекапи:")
        lines += [f"• {c.next_due_date} — {c.title}" for c in upcoming]
    await update.message.reply_text("\n".join(lines))


@bot_command(creds="load")
async def compare(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user, creds):
    """/compare [тижнів] — compare current fitness with the same span a year ago (NF-06).
    Pure DB read + one Sonnet call; no Garmin fetch, so no MFA risk.

    ``/compare route`` (NF-33) is a different question answered from the same command: the
    passes of each recognised route, GAP-honest, with **zero** LLM cost — the comparison is
    arithmetic, not narration."""
    from app import compare as compare_mod
    from app.analysis.service import run_compare

    if ctx.args and ctx.args[0].lower() in ("route", "маршрут", "коло"):
        await _compare_routes(update, session, user)
        return

    weeks = compare_mod.parse_period(ctx.args)
    logger.info(f"CMD /compare {weeks}w")
    await update.message.reply_text("Порівнюю тебе з тобою рік тому…")
    try:
        text = await run_compare(
            session, user_id=user.id, weeks=weeks, api_key=creds.anthropic_key
        )
    except AnalystError as e:
        logger.error(f"ANALYST {e}")
        await update.message.reply_text(str(e))
        return
    if not text:
        await update.message.reply_text(
            "Замало історії для порівняння — треба дані і за цей період, і за той самий "
            "період рік тому. Повернись, коли назбирається історія "
            "(або зроби бекфіл GDPR-експорту)."
        )
        return
    cur_start, cur_end, past_start, past_end = compare_mod.window_pair(dt.date.today(), weeks)
    header = (f"📅 Ти зараз ({compare_mod.fmt_range(cur_start, cur_end)}) "
              f"проти себе рік тому ({compare_mod.fmt_range(past_start, past_end)}):\n\n")
    await update.message.reply_text(header + text)
    # NF-32: the same weeks as a picture — after the text, best-effort.
    from app import tgcharts
    await tgcharts.send_chart(ctx.bot, update.effective_chat.id,
                              tgcharts.compare_chart(session, user.id, weeks))


async def _compare_routes(update: Update, session, user) -> None:
    """NF-33 ``/compare route``: every recognised route with ≥2 passes, newest pass first,
    compared on GAP pace against that route's best. Pure DB + arithmetic — no Claude call, so
    it costs nothing and can be pressed as often as the runner likes."""
    from app import routes as routes_mod
    from app.garmin.repository import routes as routes_repo

    known = await routes_repo.list_routes(session, user.id)
    blocks = []
    for route in known:
        passes = await routes_repo.route_passes(session, user.id, route.id)
        if len(passes) < 2:
            continue
        current, history = passes[-1], passes[:-1]
        comparison = routes_mod.build_comparison(current, history)
        line = routes_mod.summary(comparison, route.name or f"Маршрут #{route.id}")
        if line:
            dist = current.get("dist_km")
            head = f"{line}\n   останнє: {current.get('date')}"
            blocks.append(head + (f", {dist:.1f} км" if dist else ""))
    if not blocks:
        await update.message.reply_text(
            "Поки нема маршруту, який ти пробіг(ла) двічі — або в пробіжках немає GPS.\n"
            "Історію можна розкластерувати разово: `app.cli backfill-routes`."
        )
        return
    await update.message.reply_text(
        "🔁 Твої повторювані маршрути (GAP-темп, чесно до рельєфу):\n\n"
        + "\n\n".join(blocks)
    )


@bot_command(creds="load")
async def wrapped(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user, creds):
    """/wrapped [рік|квартал] — a celebratory season recap (NF-07). Pure DB read + one Opus
    call; no Garmin fetch, so no MFA risk."""
    from app import wrapped as wrapped_mod
    from app.analysis.service import run_wrapped

    period = wrapped_mod.parse_period(ctx.args)
    logger.info(f"CMD /wrapped {period}")
    await update.message.reply_text(
        f"Збираю твій підсумок ({wrapped_mod.label(period)})… це трохи коштує, тому раз "
        "на сезон 🙂")
    try:
        text = await run_wrapped(
            session, user_id=user.id, period=period, api_key=creds.anthropic_key
        )
    except AnalystError as e:
        logger.error(f"ANALYST {e}")
        await update.message.reply_text(str(e))
        return
    if not text:
        await update.message.reply_text(
            "Замало історії для підсумку — назбирай кілька пробіжок (або зроби бекфіл "
            "GDPR-експорту) і повертайся."
        )
        return
    start, end = wrapped_mod.period_window(dt.date.today(), period)
    header = f"✨ Твій {wrapped_mod.label(period)}: {wrapped_mod.fmt_range(start, end)}\n\n"
    await update.message.reply_text(header + text)


@bot_command(creds="load")
async def insights(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user, creds):
    """/insights — personal correlation findings (NF-02): "what actually affects you". Pure
    DB read + one Sonnet call only when there's a significant pattern; no Garmin, no MFA."""
    from app.analysis.service import run_insights

    logger.info("CMD /insights")
    await update.message.reply_text("Шукаю закономірності у твоїх даних…")
    try:
        text = await run_insights(session, user_id=user.id, api_key=creds.anthropic_key)
    except AnalystError as e:
        logger.error(f"ANALYST {e}")
        await update.message.reply_text(str(e))
        return
    if not text:
        await update.message.reply_text(
            "Поки що не бачу статистично надійних закономірностей — треба більше історії "
            "відновлення (сон/HRV/стрес за кілька тижнів). Повернись пізніше 🙂"
        )
        return
    await update.message.reply_text("🔎 Що на тебе впливає:\n\n" + text)
    from app import tgcharts
    await tgcharts.send_chart(ctx.bot, update.effective_chat.id,
                              tgcharts.insights_chart(session, user.id))


@bot_command
async def whatif_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/whatif <сценарій> — NF-29: "а що, якщо…" by arithmetic. Pure DB read + pure maths:
    **no Claude call on any path**, including a request it can't parse (that gets the syntax
    hint, never an LLM fallback). A moved race / an absence offers «Застосувати», which hands
    the request to the ordinary paid, confirm-first plan edit."""
    from app import whatif

    text = " ".join(ctx.args or []).strip()
    logger.info(f"CMD /whatif {text[:40]}")
    if not text:
        await update.message.reply_text(whatif.HELP)
        return
    scenario = whatif.parse(text)
    if scenario is None:
        await update.message.reply_text("Не впізнав сценарій.\n\n" + whatif.HELP)
        return
    result = await _whatif_result(session, user, scenario)
    kb = None
    if result["apply"]:
        sc = result["scenario"]
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(
            "Застосувати до плану",
            callback_data=f"wi:{sc.target_shift_weeks}:{sc.skip_days}")]])
    await update.message.reply_text(whatif.summary(result), reply_markup=kb)


async def _whatif_result(session, user, scenario) -> dict:
    from app import whatif

    inputs = await repository.whatif_inputs(session, user.id, today=user_today(user))
    return whatif.simulate(inputs, scenario, warn_acwr=settings.FORECAST_ACWR_WARN,
                           high_acwr=settings.FORECAST_ACWR_HIGH)


async def whatif_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """«Застосувати» under a /whatif answer → the existing plan-edit path (``_plan_edit``:
    one paid proposal, applied only on its own ✅). The request is rebuilt from the scenario
    here rather than carried in callback_data, which Telegram caps at 64 bytes."""
    from app import whatif

    q = update.callback_query
    await q.answer()
    try:
        _tag, shift, skip = q.data.split(":")
        scenario = whatif.Scenario(target_shift_weeks=int(shift), skip_days=int(skip))
    except ValueError:
        return
    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        result = await _whatif_result(session, user, scenario)
    if not result["apply"]:
        await q.message.reply_text("Немає активного плану, до якого це застосувати.")
        return
    await q.edit_message_reply_markup(reply_markup=None)
    await _plan_edit(update, ctx, result["apply"])


@bot_command
async def risk(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/risk — the injury-radar signals right now (NF-04). Pure DB read, no LLM/Garmin: the
    detector is zero-LLM, so this is instant and free."""
    from app import injury
    from app.analysis.service import build_injury_assessment

    logger.info("CMD /risk")
    a = await build_injury_assessment(session, user_id=user.id)
    if a.level == "calibrating":
        await update.message.reply_text(
            f"🩺 Травматичний радар ще калібрується — треба ≥{settings.INJURY_MIN_HISTORY_DAYS} "
            f"днів історії (зараз {a.history_days}). Збираю дані, попереджу, якщо щось насторожить."
        )
        return
    if not a.actionable:
        await update.message.reply_text(
            "🟢 Тривожних сигналів немає. Навантаження, відновлення й самопочуття в нормі — "
            "тримай так."
        )
        return
    await update.message.reply_text(injury.summary(a))


@bot_command
async def health(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/health — proactive recovery alerts right now (EP-08). Pure DB read, no LLM/Garmin:
    the detector is zero-LLM (personal-baseline anomalies), so this is instant and free."""
    from app import health as health_mod
    from app.analysis.service import build_health_alerts

    logger.info("CMD /health")
    report = await build_health_alerts(session, user_id=user.id)
    if report.level == "calibrating":
        await update.message.reply_text(
            f"🩺 Алерти відновлення ще калібруються — треба ≥{settings.HEALTH_MIN_HISTORY_DAYS} "
            f"днів історії (зараз {report.history_days}). Збираю базлайн, попереджу, якщо метрики "
            f"поповзуть у поганий бік."
        )
        return
    if not report.actionable:
        await update.message.reply_text(
            "🟢 Відновлення в нормі — HRV, пульс спокою, сон і стрес у межах твого коридору."
        )
        return
    await update.message.reply_text(health_mod.summary(report))


async def activity(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args or not ctx.args[0].isdigit():
        await update.message.reply_text(
            "Вкажи id активності, напр.: /activity 5  (список — /activities). "
            "Додай force, щоб перегенерувати розбір: /activity 5 force"
        )
        return
    row_id = int(ctx.args[0])
    # ST-19: "/activity <id> force" regenerates a stored analysis (bypasses the dedup cache
    # for one paid re-run) instead of returning the same cached text.
    force = any(a.lower() == "force" for a in ctx.args[1:])
    logger.info(f"CMD /activity {row_id}{' force' if force else ''}")
    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        act = await repository.get_activity(session, user.id, row_id)
        if act is None:
            await update.message.reply_text(f"Активність #{row_id} не знайдено.")
            return
        await update.message.reply_text(
            "Перегенеровую розбір..." if force else "Аналізую активність...")
        async with user_runtime(session, user) as creds:
            try:
                text = await run_activity_analysis(
                    session, act, user_id=user.id, api_key=creds.anthropic_key, force=force
                )
                await session.commit()   # run_activity_analysis stores act.analysis, caller commits
            except AnalystError as e:
                logger.error(f"ANALYST {e}")
                await update.message.reply_text(str(e))
                return
    # Offer the post-run check-in (EP-12) unless it's already been answered.
    if act.subjective:
        await update.message.reply_text(text)
    else:
        await update.message.reply_text(
            f"{text}\n\n{CHECKIN_PROMPT}", reply_markup=checkin_keyboard(act.id)
        )
    # A regenerated analysis may say "raise the targets" — follow it with the same
    # pace-target proposal the activity watch sends after a fresh one.
    if force:
        from app.garmin.credentials import load_credentials
        from bot.jobs import _calibration_check

        async with async_session_maker() as session:
            user = await _resolve_user(update, session)
            act = await repository.get_activity(session, user.id, row_id) if user else None
            if act is not None:
                await _calibration_check(ctx, session, user, load_credentials(user), act)


# ---------- POST-RUN CHECK-IN (EP-12) ----------

# The check-in status footer is appended below the activity analysis; we split it off
# the current message text on each edit so re-taps rewrite (never stack) the footer.
_CI_SEP = "\n— — —\n"
# Common running niggles, shared with the web check-in (UI-04) so both entry points offer
# and store the SAME words — see app.subjective. Kept to buttons (not free text) so the
# state stays entirely in callback_data — see the EP-12 pitfall.
_PAIN_PARTS = subjective.PAIN_PARTS


# Shown above the RPE 1-10 buttons so the numbers are self-explanatory without a legend
# tap — "1" alone next to a run recap reads as noise, not a question.
CHECKIN_PROMPT = "Наскільки важко відчувалось (RPE)? 1 — дуже легко, 10 — межа можливостей:"


def checkin_keyboard(aid: int) -> InlineKeyboardMarkup:
    """RPE 1–10 (one tap) + a «щось боліло» opener. ``aid`` is the DB activity id, so the
    callback is fully stateless."""
    rpe = [InlineKeyboardButton(str(n), callback_data=f"ci:rpe:{aid}:{n}") for n in range(1, 11)]
    return InlineKeyboardMarkup([
        rpe[:5], rpe[5:],
        [InlineKeyboardButton("🩹 Щось боліло", callback_data=f"ci:pain:{aid}")],
    ])


def _pain_keyboard(aid: int) -> InlineKeyboardMarkup:
    """Body-part buttons + a «без болю» dismiss — the second (optional) tap."""
    parts = [InlineKeyboardButton(lbl, callback_data=f"ci:part:{aid}:{slug}")
             for slug, lbl in _PAIN_PARTS]
    return InlineKeyboardMarkup([
        parts[:4], parts[4:],
        [InlineKeyboardButton("🆗 Без болю", callback_data=f"ci:ok:{aid}")],
    ])


def _ci_render(current_text: str, status: str) -> str:
    """Rebuild the message: the original analysis (everything before the footer marker)
    plus the fresh check-in status line."""
    base = current_text.split(_CI_SEP)[0].rstrip()
    return f"{base}{_CI_SEP}{status}"


# ---------- COACH MEMORY (EP-18) ----------

@bot_command
async def forget_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/forget — list what the coach remembers; ``/forget <id|текст>`` deletes one fact and
    stop-lists it so it can't be rediscovered. The correction channel the profile needs: a
    wrong fact nobody can delete quietly steers advice for months."""
    from app import profile as profile_rules
    from app.db import profile as profile_db

    arg = " ".join(ctx.args or []).strip()
    logger.info(f"CMD /forget {arg[:60]}")
    facts, stoplist = await profile_db.get_profile(session, user.id)
    if not facts:
        await update.message.reply_text(
            "Коуч поки нічого про тебе не запамʼятав. Профіль наповнюється з тижневих підсумків."
        )
        return
    if not arg:
        lines = [f"{f['id']} · {f['text']}" for f in profile_rules.select(facts)]
        await update.message.reply_text(
            "🧠 Що коуч памʼятає:\n\n" + "\n".join(lines) +
            "\n\nЩоб прибрати: /forget <id> (або текст факту). Повний список — /me/profile."
        )
        return
    facts, stoplist, removed = profile_rules.forget(facts, stoplist, arg)
    if not removed:
        await update.message.reply_text("Не знайшов такого факту. Список — просто /forget.")
        return
    await profile_db.save_profile(session, user.id, facts, stoplist)
    await session.commit()
    await update.message.reply_text("✅ Прибрав і більше не згадуватиму цього.")


# ---------- AWAY PERIODS (NF-34) ----------

AWAY_HELP = (
    "🏖 Відсутність — щоб тренер знав, що ти не зник, а у відпустці/поїздці, і що саме "
    "там робитимеш.\n\n"
    "Приклади:\n"
    "/away 16.08-24.08 кайт тиждень в Дахабі\n"
    "/away 20.12 на 10 днів гори, ходитиму по 15 км\n"
    "/away стоп — прибрати найближчу/поточну\n\n"
    "Пропущені тренування в ці дні не рахуються як зрив плану, а тижневий підсумок "
    "пояснить обсяг саме цим."
)


@bot_command
async def away_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/away — show declared absences; ``/away <дати> <що робитиму>`` records one;
    ``/away стоп`` removes the current/next one.

    Zero Claude calls: the dates and the kind are parsed in ``app.away`` (pure), and the
    free text is stored verbatim as the note. The same fact can also arrive through a
    ``/plan`` edit ("зсунь тренування, я у відпустці") — both land in the same table."""
    arg = " ".join(ctx.args or []).strip()
    today = user_today(user)
    logger.info(f"CMD /away {arg[:60]}")
    rows = await away_db.list_periods(session, user.id, since=today)

    if arg.lower() in {"стоп", "стop", "-", "скасувати", "clear", "stop"}:
        if not rows:
            await update.message.reply_text("Немає запланованої відсутності.")
            return
        target = rows[0]
        await away_db.delete(session, user.id, target["id"])
        await session.commit()
        await update.message.reply_text(f"✅ Прибрав: {away_mod.describe(target)}")
        return

    if not arg:
        if not rows:
            await update.message.reply_text(AWAY_HELP)
            return
        lines = [f"• {away_mod.describe(r)}" for r in rows]
        await update.message.reply_text(
            "🏖 Оголошена відсутність:\n\n" + "\n".join(lines) +
            "\n\nДодати ще: /away 16.08-24.08 кайт. Прибрати найближчу: /away стоп"
        )
        return

    start, end = away_mod.parse_dates(arg, today)
    note = away_mod.strip_meta(arg)
    try:
        data = away_mod.normalize(start, end, away_mod.parse_kind(arg), note, today=today)
    except away_mod.AwayError as e:
        await update.message.reply_text(str(e))
        return
    await away_db.save(session, user.id, data)
    await session.commit()
    logger.info(f"AWAY stored user={user.id} {data['start_date']}..{data['end_date']} "
                f"kind={data['kind']} (from /away)")
    await update.message.reply_text(
        f"✅ Записав: {away_mod.describe(data)}\n\n"
        "Тренер це врахує — і в ранкових звітах, і в тижневому підсумку. "
        "Якщо треба ще й посунути тренування — напиши /plan з проханням."
    )


# ---------- LIFESTYLE LOG (NF-28) ----------

LIFESTYLE_PROMPT = (
    "Що сьогодні було? (можна кілька; мовчання — теж нормально)"
)
# The status footer under the keyboard, rewritten in place on each tap — same trick as
# the check-in footer above, so re-taps never stack.
_LS_SEP = "\n— — —\n"


def lifestyle_keyboard(date: str, tags=None) -> InlineKeyboardMarkup:
    """Tag toggles + a «нічого» button. ``date`` rides in the callback data, so the whole
    thing is stateless and a prompt left unanswered overnight still writes to the right day.

    Selected tags are marked with a leading ✓ so the message itself shows what's stored —
    there is no other place a one-tap feature can show its state."""
    from app.db import lifestyle as lifestyle_db

    chosen = set(tags or [])
    buttons = [
        InlineKeyboardButton(
            ("✓ " if slug in chosen else "") + lifestyle_db.label(slug),
            callback_data=f"ls:t:{date}:{slug}",
        )
        for slug in lifestyle_db.TAG_ORDER
    ]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    # The last row always ENDS the prompt (lifestyle_callback drops the keyboard on it).
    # Which of the two it is depends on whether anything is logged: offering "нічого
    # такого" next to three ticked tags invites a tap that silently wipes them.
    rows.append([
        InlineKeyboardButton("✔️ Готово", callback_data=f"ls:done:{date}")
        if chosen else
        InlineKeyboardButton("✅ Нічого такого", callback_data=f"ls:none:{date}")
    ])
    return InlineKeyboardMarkup(rows)


def _lifestyle_status(tags) -> str:
    from app.db import lifestyle as lifestyle_db

    if not tags:
        return "✅ Записав: нічого такого."
    return "✅ Записав: " + ", ".join(lifestyle_db.label(t) for t in tags) + "."


def _ls_render(current_text: str, status: str) -> str:
    return f"{current_text.split(_LS_SEP)[0].rstrip()}{_LS_SEP}{status}"


async def lifestyle_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle the evening tag buttons. ``ls:t:<date>:<slug>`` toggles one tag;
    ``ls:none:<date>`` stores an EMPTY list — which is data, not a dismissal: without those
    "nothing happened" nights there is no control group and no association can ever be
    computed. ``ls:done:<date>`` writes nothing (each toggle already did) and just closes
    the prompt. Zero Claude calls; a pure DB write."""
    q = update.callback_query
    await q.answer()
    from app.db import lifestyle as lifestyle_db

    parts = q.data.split(":")
    action, date = parts[1], parts[2]
    async with async_session_maker() as session:
        user = await users.get_by_chat_id(session, q.message.chat.id)
        if user is None or not (user.is_active and user.is_approved):
            await q.edit_message_text(_NOT_REGISTERED)
            return
        if action == "none":
            tags = (await lifestyle_db.upsert(session, user.id, date, [])).tags
        elif action == "done":
            row = await lifestyle_db.get_day(session, user.id, date)
            tags = list(row.tags or []) if row else []
        else:
            tags = await lifestyle_db.toggle_tag(session, user.id, date, parts[3])
    # A keyboard still on screen means the bot is waiting for more input, so a terminal
    # answer has to take it away — the rule checkin_callback already follows. Toggling
    # keeps it (the prompt says «можна кілька»); "нічого такого" and "готово" end it.
    # Without this the buttons sat under «✅ Записав: …» forever, looking unanswered.
    await q.edit_message_text(
        _ls_render(q.message.text, _lifestyle_status(tags)),
        reply_markup=None if action in ("none", "done") else lifestyle_keyboard(date, tags),
    )


@bot_command
async def log_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/log [вчора|YYYY-MM-DD] <теги> — the typed fallback for the evening buttons, and the
    only way to fill in a day already gone («/log вчора пиво»). Bare ``/log`` opens today's
    keyboard. Upsert, so logging the same day twice corrects it rather than duplicating."""
    from app.core.tz import user_today
    from app.db import lifestyle as lifestyle_db

    arg = " ".join(ctx.args or [])
    logger.info(f"CMD /log {arg}")
    today = user_today(user)
    if not arg.strip():
        row = await lifestyle_db.get_day(session, user.id, today.isoformat())
        await update.message.reply_text(
            LIFESTYLE_PROMPT,
            reply_markup=lifestyle_keyboard(today.isoformat(), row.tags if row else None),
        )
        return

    date = lifestyle_db.parse_date(arg, today)
    if date is None:
        await update.message.reply_text(
            f"Можу записати лише за останні {lifestyle_db.BACKDATE_MAX_DAYS} днів "
            f"і не наперед. Приклад: /log вчора пиво"
        )
        return
    tags = lifestyle_db.parse_tags(arg)
    row = await lifestyle_db.upsert(session, user.id, date.isoformat(), tags)
    when = "сьогодні" if date == today else date.isoformat()
    await update.message.reply_text(
        f"{_lifestyle_status(row.tags)} ({when})",
        reply_markup=lifestyle_keyboard(date.isoformat(), row.tags),
    )


# ---------- DAYTIME MOOD/ENERGY CHECK-IN (NF-35) ----------

DAYTIME_PROMPT = "Як ти сьогодні вдень? (заряд, настрій, роздратованість — окремо)"
_DT_SEP = "\n— — —\n"


def _header(text: str) -> InlineKeyboardButton:
    """A non-interactive row label — Telegram inline keyboards have no other way to caption
    a group of buttons, and without one two 1-5 rows back to back (mood, irritability) are
    impossible to tell apart at a glance (the reported bug: a tap meant for irritability
    landed as mood, because nothing on screen said which row was which)."""
    return InlineKeyboardButton(text, callback_data="dt:noop")


def _chunk(buttons: list, size: int) -> List[list]:
    return [buttons[i:i + size] for i in range(0, len(buttons), size)]


def daytime_keyboard(date: str, row=None) -> InlineKeyboardMarkup:
    """Three independent single-pick groups (energy / mood / irritability), each with its
    own header and full text+emoji labels — never a bare "1".."5" a reader has to guess the
    direction of — and each re-rendered with a ✓ on the current pick, so a tap on a
    different value in the same group changes the answer rather than adding to it."""
    from app.db import lifestyle as lifestyle_db

    energy = getattr(row, "energy_level", None)
    mood = getattr(row, "mood", None)
    irr = getattr(row, "irritability", None)

    energy_row = [
        InlineKeyboardButton(
            ("✓ " if slug == energy else "") + lifestyle_db.energy_label(slug),
            callback_data=f"dt:e:{date}:{slug}",
        )
        for slug in lifestyle_db.ENERGY_ORDER
    ]
    mood_buttons = [
        InlineKeyboardButton(
            ("✓ " if n == mood else "") + lifestyle_db.MOOD_LABELS[n],
            callback_data=f"dt:m:{date}:{n}",
        )
        for n in lifestyle_db.MOOD_LABELS
    ]
    irr_buttons = [
        InlineKeyboardButton(
            ("✓ " if n == irr else "") + lifestyle_db.IRRITABILITY_LABELS[n],
            callback_data=f"dt:i:{date}:{n}",
        )
        for n in lifestyle_db.IRRITABILITY_LABELS
    ]
    return InlineKeyboardMarkup([
        [_header("🔋 Заряд")],
        energy_row,
        [_header("🙂 Настрій")],
        *_chunk(mood_buttons, 3),
        [_header("😤 Роздратованість")],
        *_chunk(irr_buttons, 3),
        [InlineKeyboardButton("✔️ Готово", callback_data=f"dt:done:{date}")],
    ])


def _daytime_status(row) -> str:
    from app.db import lifestyle as lifestyle_db

    if row is None or not any((row.energy_level, row.mood, row.irritability)):
        return "Ще нічого не позначено."
    bits = []
    if row.energy_level:
        bits.append(lifestyle_db.energy_label(row.energy_level))
    if row.mood:
        bits.append(f"настрій {lifestyle_db.MOOD_LABELS[row.mood]}")
    if row.irritability:
        bits.append(f"роздратованість {lifestyle_db.IRRITABILITY_LABELS[row.irritability]}")
    return "✅ Записав: " + ", ".join(bits) + "."


def _dt_render(current_text: str, status: str) -> str:
    return f"{current_text.split(_DT_SEP)[0].rstrip()}{_DT_SEP}{status}"


async def daytime_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle the daytime check-in buttons (``dt:e|m|i:<date>:<value>``, ``dt:done:<date>``,
    ``dt:edit:<date>`` to reopen after done, ``dt:noop`` for the row-header buttons).
    Zero Claude calls; a pure DB write, guarded the same way ``/mood`` is — a user who
    disabled tracking after the prompt went out still shouldn't have taps silently no-op."""
    q = update.callback_query
    parts = q.data.split(":")
    action = parts[1]
    if action == "noop":
        await q.answer()   # a header button — pure caption, not a pick
        return
    await q.answer()
    date = parts[2]
    from app.db import lifestyle as lifestyle_db

    async with async_session_maker() as session:
        user = await users.get_by_chat_id(session, q.message.chat.id)
        if user is None or not (user.is_active and user.is_approved):
            await q.edit_message_text(_NOT_REGISTERED)
            return
        if not user.mood_tracking_enabled:
            await q.edit_message_text(
                "Відстеження настрою вимкнено в /settings — ця кнопка більше не працює."
            )
            return
        if action in ("done", "edit"):
            row = await lifestyle_db.get_day(session, user.id, date)
        elif action == "e":
            row = await lifestyle_db.upsert_daytime(session, user.id, date,
                                                      energy_level=parts[3])
        elif action == "m":
            row = await lifestyle_db.upsert_daytime(session, user.id, date,
                                                      mood=int(parts[3]))
        else:  # "i"
            row = await lifestyle_db.upsert_daytime(session, user.id, date,
                                                      irritability=int(parts[3]))
    if action == "done":
        # Closing is not final — a wrong tap is common on a 5-point scale, so the way back
        # in stays one tap away instead of forcing a fresh /mood.
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("✏️ Змінити", callback_data=f"dt:edit:{date}")]])
    else:
        markup = daytime_keyboard(date, row)
    await q.edit_message_text(
        _dt_render(q.message.text, _daytime_status(row)), reply_markup=markup)


@bot_command
async def mood_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/mood — open today's daytime check-in. Opt-in (NF-35): off unless the user turned
    it on in /settings, since this is a second daily interrupt on top of the evening log."""
    from app.core.tz import user_today
    from app.db import lifestyle as lifestyle_db

    if not user.mood_tracking_enabled:
        await update.message.reply_text(
            "Відстеження денного настрою вимкнено. Увімкни його в /settings, якщо хочеш "
            "щодня відмічати заряд/настрій/роздратованість і шукати закономірності."
        )
        return
    today = user_today(user).isoformat()
    row = await lifestyle_db.get_day(session, user.id, today)
    await update.message.reply_text(
        DAYTIME_PROMPT, reply_markup=daytime_keyboard(today, row)
    )


async def checkin_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle the RPE / pain buttons. Callback data carries the activity id, so no chat
    state is kept. Re-tapping overwrites the stored value (repository.set_subjective)."""
    q = update.callback_query
    await q.answer()
    # ci:rpe:<aid>:<n> | ci:pain:<aid> | ci:part:<aid>:<slug> | ci:ok:<aid>
    parts = q.data.split(":")
    action, aid = parts[1], int(parts[2])
    async with async_session_maker() as session:
        user = await users.get_by_chat_id(session, q.message.chat.id)
        if user is None or not (user.is_active and user.is_approved):
            await q.edit_message_text(_NOT_REGISTERED)
            return

        if action == "pain":
            # Open the body-part picker without touching stored data yet.
            await q.edit_message_text(
                _ci_render(q.message.text, "🩹 Що саме боліло?"),
                reply_markup=_pain_keyboard(aid),
            )
            return

        if action == "rpe":
            act = await repository.set_subjective(session, user.id, aid, rpe=int(parts[3]))
            status, kb = (f"✅ RPE {parts[3]}/10. Щось боліло?", _pain_keyboard(aid))
        elif action == "part":
            note = subjective.part_label(parts[3])
            act = await repository.set_subjective(session, user.id, aid, note=note)
            status, kb = (f"✅ Записав: 🩹 {note}.", None)
        else:  # ok — no pain
            act = await repository.set_subjective(session, user.id, aid, pain=False)
            status, kb = ("✅ Записав: болю немає.", None)

        if act is None:
            await q.edit_message_text("Активність не знайдено.")
            return
        await session.commit()
    await q.edit_message_text(_ci_render(q.message.text, status), reply_markup=kb)


@bot_command
async def checkin(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """Manual post-run check-in for the last activity (if the buttons were ignored).
    ``/checkin`` → show the RPE keyboard; ``/checkin 7`` → set RPE; ``/checkin 7 коліно``
    or ``/checkin коліно`` → also record a niggle note."""
    logger.info("CMD /checkin")
    act = await repository.get_last_activity(session, user.id)
    if act is None:
        await update.message.reply_text(
            "Немає активностей для оцінки. Зроби /report, щоб синканути дані."
        )
        return

    args = ctx.args or []
    rpe, note = None, None
    if args and args[0].isdigit() and 1 <= int(args[0]) <= 10:
        rpe = int(args[0])
        note = " ".join(args[1:]).strip() or None
    elif args:
        note = " ".join(args).strip()

    if rpe is None and note is None:   # no args → offer the buttons
        head = f"{act.type or 'активність'}"
        if act.dist_km:
            head += f" · {act.dist_km:.1f} км"
        await update.message.reply_text(
            f"Як пройшло? {head} ({act.date})\n\n{CHECKIN_PROMPT}",
            reply_markup=checkin_keyboard(act.id),
        )
        return

    await repository.set_subjective(session, user.id, act.id, rpe=rpe, note=note)
    await session.commit()
    bits = []
    if rpe is not None:
        bits.append(f"RPE {rpe}/10")
    if note:
        bits.append(f"🩹 {note}")
    await update.message.reply_text("✅ Записав: " + ", ".join(bits) + ".")


# ---------- MANUAL RESYNC (ST-15) ----------

def _parse_resync_args(args, today: "dt.date"):
    """Parse ``/resync`` args into an inclusive ascending date list. No args → yesterday +
    today. Returns ``(dates, error)`` — ``error`` is ``"format"``/``"range"`` or None. A
    reversed range is swapped; a span above ``service.MAX_RESYNC_DAYS`` is rejected."""
    if not args:
        return [today - dt.timedelta(days=1), today], None
    try:
        start = dt.date.fromisoformat(args[0])
        end = dt.date.fromisoformat(args[1]) if len(args) > 1 else start
    except (ValueError, TypeError):
        return None, "format"
    if end < start:
        start, end = end, start
    span = (end - start).days + 1
    if span > service.MAX_RESYNC_DAYS:
        return None, "range"
    return [start + dt.timedelta(days=i) for i in range(span)], None


async def resync(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/resync [YYYY-MM-DD [YYYY-MM-DD]] — ST-15: force-refetch daily_metrics for a range
    (no args = yesterday+today) and upsert over. Runs in the user's Garmin runtime, so an
    MFA gate propagates to the friendly on_error message instead of a stack trace."""
    from bot.jobs import user_tz

    logger.info(f"CMD /resync {' '.join(ctx.args)}")
    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        today = dt.datetime.now(user_tz(user)).date()
        dates, error = _parse_resync_args(ctx.args, today)
        if error == "format":
            await update.message.reply_text(
                "Формат: /resync 2026-07-01 [2026-07-10]  (без аргументів — вчора+сьогодні)."
            )
            return
        if error == "range":
            await update.message.reply_text(
                f"Забагато днів — максимум {service.MAX_RESYNC_DAYS} за раз."
            )
            return
        await update.message.reply_text("Пересинковую дані з Garmin…")
        async with user_runtime(session, user):
            written, requested = await service.resync_days(session, user.id, dates)
    await update.message.reply_text(f"✅ Оновлено {written} з {requested} дн.")


async def hide(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/hide <id> [show] — ST-17: hide an activity (dup / broken track) so it drops out of
    every list, aggregate, record and plan-match and won't come back after the next sync.
    ``show`` un-hides it. Pure DB, no Garmin/Claude."""
    if not ctx.args or not ctx.args[0].isdigit():
        await update.message.reply_text(
            "Вкажи id активності: /hide 5  (показати назад: /hide 5 show). Список — /activities."
        )
        return
    row_id = int(ctx.args[0])
    show = any(a.lower() == "show" for a in ctx.args[1:])
    logger.info(f"CMD /hide {row_id}{' show' if show else ''}")
    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        act = await repository.set_activity_hidden(session, user.id, row_id, not show)
        if act is None:
            await update.message.reply_text(f"Активність #{row_id} не знайдено.")
            return
        await session.commit()
    if show:
        await update.message.reply_text(f"👁 Активність #{row_id} знову видима.")
    else:
        await update.message.reply_text(
            f"🙈 Активність #{row_id} приховано — зникла зі списків, рекордів і матчингу."
        )


async def plan(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    instruction = " ".join(ctx.args).strip()
    if instruction:
        await _plan_edit(update, ctx, instruction)
        return
    logger.info("CMD /plan")
    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        p = await repository.get_active_plan(session, user.id)
        if p is None:
            await update.message.reply_text(
                "Немає активної програми. Створи її на сторінці /plan у вебі."
            )
            return
        ws = await repository.list_workouts(session, p.id, upcoming_only=True)
    if not ws:
        await update.message.reply_text(
            f"🎯 {p.goal_label or p.goal}: майбутніх тренувань немає."
        )
        return
    lines = [f"🎯 {p.goal_label or p.goal}", ""]
    for w in ws[:10]:
        dist = f" · {w.dist_km:.1f} км" if w.dist_km else ""
        lines.append(f"{w.date}  {w.type}{dist}\n  {w.description}")
    lines.append("\nКоригувати: /plan <що змінити>")
    await update.message.reply_text("\n".join(lines))


def _proposal_view(summary: Optional[str], alt_summary: Optional[str],
                   risky: bool, ops: list, alt: list,
                   away: Optional[dict] = None, schedule: Optional[dict] = None) -> tuple:
    """Render a proposal as (text, keyboard) — shared by the first proposal and every
    ST-23 refinement of it, so a re-proposal looks exactly like the original.

    ``away`` (NF-34) is shown as its own line: the period is written on the same ✅ as the
    plan changes, so the user has to be able to SEE what will be recorded about their trip
    (and correct it — "не кайт, просто відпочинок" — before confirming).

    ``schedule`` (a weekly-schedule change) turns the proposal into a REBUILD offer: the
    change, what happens to the plan and the price ceiling, with a ✅ that says so —
    the tap starts a paid regeneration, so it must not read like a cheap edit."""
    if schedule:
        text = ("⚠️ " if risky else "") + "Пропоную перебудувати план під новий розклад:\n\n"
        text += (summary or "") + "\n\n" + "\n".join(
            f"• {line}" for line in planschedule.confirmation_lines(schedule))
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Перебудувати", callback_data="plan_apply"),
            InlineKeyboardButton("❌ Скасувати", callback_data="plan_cancel"),
        ]])
    elif risky and alt:
        # risky request → keep what the user asked AND offer the coach's safer version,
        # so the user explicitly chooses (apply-as-asked / take-suggestion / cancel).
        text = "⚠️ " + (summary or "")
        if alt_summary:
            text += "\n\n🛡 Безпечніше: " + alt_summary
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"✅ Як просив{_ops_hint(ops)}", callback_data="plan_apply")],
            [InlineKeyboardButton(f"🛡 Пропоноване{_ops_hint(alt)}",
                                  callback_data="plan_apply_alt")],
            [InlineKeyboardButton("❌ Скасувати", callback_data="plan_cancel")],
        ])
    else:
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Застосувати", callback_data="plan_apply"),
            InlineKeyboardButton("❌ Скасувати", callback_data="plan_cancel"),
        ]])
        text = "Пропоную:\n\n" + (summary or "")
    if away:
        text += f"\n\n📌 Запишу відсутність: {away_mod.describe(away)}"
    return text + PROPOSAL_HINT, kb


async def _retire_proposal_message(ctx: ContextTypes.DEFAULT_TYPE,
                                   pending: Optional[dict]) -> None:
    """Drop the confirm keyboard off the previous proposal message (ST-23) so only the
    newest one is tappable — the pending state is single-use, so a stale ✅ would either
    apply a proposal whose text the user never saw or read back nothing at all.
    Best-effort: an already-edited/deleted message never breaks the new proposal."""
    msg = (pending or {}).get("message") or {}
    if not (msg.get("chat_id") and msg.get("message_id") and getattr(ctx, "bot", None)):
        return
    try:
        await ctx.bot.edit_message_reply_markup(
            chat_id=msg["chat_id"], message_id=msg["message_id"], reply_markup=None,
        )
    except Exception:
        logger.debug("previous proposal keyboard not retired", exc_info=True)


async def _plan_edit(update: Update, ctx: ContextTypes.DEFAULT_TYPE, instruction: str):
    """Propose a free-text plan change and offer confirm/cancel buttons.

    ST-23: when a proposal is already pending (unconfirmed), ``instruction`` is treated as
    a follow-up **to that proposal** — a question about it (answered, the proposal stays
    on the table) or a correction (a complete new proposal replacing it) — instead of a
    fresh, context-free edit. Every turn carries the dialogue so far, so "краще 8 км"
    after "перенеси довгу на суботу" means the Saturday long run, not a stray 8 km.
    """
    # A command, or NF-29's «Застосувати» button (a callback — then the reply goes under
    # the /whatif answer the button was on).
    msg = update.message or update.callback_query.message
    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        pending = await repository.get_pending_plan_edit(session, user.id)
        logger.info(f"CMD /plan {'follow-up' if pending else 'edit'}: {instruction[:60]}")
        await msg.reply_text(
            "Думаю над уточненням..." if pending else "Думаю над змінами..."
        )
        async with user_runtime(session, user) as creds:
            try:
                _plan, edit = await run_plan_edit(
                    session, user_id=user.id, instruction=instruction,
                    api_key=creds.anthropic_key, pending=pending,
                )
            except AnalystError as e:
                logger.error(f"ANALYST {e}")
                await msg.reply_text(str(e))
                return

    # NF-34: an away period the model recognised in the request ("зсунь усе, я у відпустці
    # 16-24.08 — кайт"). Stored WITH the proposal and written only on ✅, so declining the
    # plan change declines the whole decision.
    # A refinement ("краще 8 км") returns a full new operation set and usually says nothing
    # about the trip again, so the pending period carries forward rather than evaporating
    # on the second turn.
    away = away_mod.from_op(edit.away) or (pending or {}).get("away")
    # A weekly-schedule change («3 пробіжки замість 2») — its ✅ regenerates the rest of the
    # plan (plan_callback), so it replaces any operations the model also returned.
    try:
        schedule = schedule_proposal(_plan, edit.schedule)
    except AnalystError as e:
        await msg.reply_text(str(e))
        return
    if schedule:
        ops, alt = [], []
        summary, alt_summary, risky = edit.summary, None, edit.risky
    elif edit.operations:
        ops = [op.model_dump() for op in edit.operations]
        alt = [op.model_dump() for op in (edit.alt_operations or [])]
        summary, alt_summary, risky = edit.summary, edit.alt_summary, edit.risky
    elif pending:
        # a pure question about the pending proposal — answer it and keep the proposal
        # itself intact (its ops/summary carry over untouched).
        ops, alt = pending.get("ops") or [], pending.get("alt") or []
        summary, alt_summary = pending.get("summary"), pending.get("alt_summary")
        risky = bool(pending.get("risky"))
        schedule = pending.get("schedule")
    elif away:
        # No plan operations, but the trip itself is worth recording — "я у відпустці
        # 16-24.08, кайт" with nothing to move is a perfectly normal thing to say.
        ops, alt = [], []
        summary, alt_summary, risky = edit.summary, None, False
    else:
        await msg.reply_text(edit.summary or "Не зрозумів, що змінити.")
        return

    text, kb = _proposal_view(summary, alt_summary, risky, ops, alt, away, schedule)
    if edit.answer:
        text = edit.answer + "\n\n" + text
    # The new message carries the only live buttons; the previous one loses its keyboard.
    await _retire_proposal_message(ctx, pending)
    sent = await msg.reply_text(text, reply_markup=kb)

    async with async_session_maker() as session:
        await repository.set_pending_plan_edit(
            session, user.id, ops, alt,
            summary=summary, alt_summary=alt_summary, risky=risky,
            instruction=(pending or {}).get("instruction") or instruction,
            thread=repository.append_thread(pending, instruction,
                                            edit.answer or edit.summary) if pending else [],
            message=_message_ref(sent),
            away=away, schedule=schedule,
        )


def _message_ref(sent) -> Optional[dict]:
    """``{chat_id, message_id}`` of a just-sent message, or None when the transport
    didn't return one (a fake message object in tests, a stubbed bot)."""
    chat = getattr(sent, "chat_id", None)
    mid = getattr(sent, "message_id", None)
    return {"chat_id": chat, "message_id": mid} if chat and mid else None


async def plan_followup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """ST-23: a plain (non-command) text message while a plan proposal is unconfirmed is
    a follow-up to it — so the user can just type «а чому саме субота?» or «краще 8 км»
    instead of retyping ``/plan ...``. With no pending proposal the text is a question
    to the coach — handled exactly like ``/ask <text>``."""
    if update.message is None or not (update.message.text or "").strip():
        return
    text = update.message.text.strip()
    async with async_session_maker() as session:
        # Resolved quietly (not via _resolve_user): random text from an unknown chat
        # shouldn't earn an unsolicited "you are not registered" reply.
        user = await users.get_by_chat_id(session, update.message.chat.id)
        if user is None or not (user.is_active and user.is_approved):
            return
        pending = await repository.get_pending_plan_edit(session, user.id)
    if not pending:
        logger.info(f"TEXT→/ask {text[:60]}")
        await _ask_question(update, ctx, text)
        return
    await _plan_edit(update, ctx, text)


async def sick(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/sick [днів] — NF-03: ремонт плану після хвороби/подорожі одним тапом. Опційний
    аргумент — скільки днів уже пропущено/буде пропущено (напр. "/sick 3"); без нього —
    консервативний дефолт (сьогодні-завтра легко). Пропонує перебудову блоку через той
    самий confirm-флоу, що /plan <текст> (плюс skip у палітрі дій)."""
    from app.analysis.service import run_sick_check
    from app.garmin.credentials import load_credentials

    days_missed = 0
    if ctx.args and ctx.args[0].isdigit():
        days_missed = int(ctx.args[0])
    logger.info(f"CMD /sick days_missed={days_missed}")
    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        await update.message.reply_text("Перебудовую план під хворобу/подорож…")
        creds = load_credentials(user)
        try:
            _plan, edit = await run_sick_check(
                session, user_id=user.id, days_missed=days_missed,
                api_key=creds.anthropic_key,
            )
        except AnalystError as e:
            logger.error(f"ANALYST {e}")
            await update.message.reply_text(str(e))
            return
    if _plan is None:
        await update.message.reply_text(
            "Немає активної програми. Створи її на сторінці /plan у вебі."
        )
        return
    if not edit.operations:
        await update.message.reply_text(edit.summary or "Перебудовувати нічого.")
        return
    sent = await update.message.reply_text(
        "🤒 Пропоную перебудову:\n\n" + edit.summary + PROPOSAL_HINT,
        reply_markup=_sick_keyboard(),
    )
    async with async_session_maker() as session:
        await _store_sick_proposal(session, user.id, edit, days_missed, sent)


def _sick_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Застосувати", callback_data="plan_apply"),
        InlineKeyboardButton("❌ Скасувати", callback_data="plan_cancel"),
    ]])


async def _store_sick_proposal(session, user_id: int, edit, days_missed: int, sent) -> None:
    """Park a sick-mode rebuild as the pending plan edit, with the ST-23 dialogue extras so
    a follow-up question/correction refines it through the same path as a /plan proposal.
    Shared by ``/sick`` and the NF-18 auto-trigger's ✅."""
    await repository.set_pending_plan_edit(
        session, user_id, [op.model_dump() for op in edit.operations], [],
        summary=edit.summary,
        instruction=f"хвороба/подорож: пропущено днів {days_missed}",
        message=_message_ref(sent),
    )


def _ops_hint(ops: list) -> str:
    """A short hint for a button label — the first op's distance, else an exercise swap."""
    for o in ops:
        d = o.get("dist_km")
        if d:
            return f" · {d:.0f} км"
    for o in ops:
        if o.get("action") == "add" and o.get("type") == "strength":
            nm = (o.get("strength") or {}).get("name") or o.get("description")
            return f" · 🏋️ {nm}" if nm else " · 🏋️ силова"
    for o in ops:
        if o.get("action") == "swap_exercise" and o.get("to_category"):
            from app.garmin import exercises
            return f" · {exercises.label(o['to_category'])}"
    return ""


async def plan_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Confirm/reject a free-text ``/plan <text>``/``/sick`` proposal. Pending ops live
    in ``bot_state`` (EP-11, ``repository.pop_pending_plan_edit``) rather than
    ``context.user_data``, so a proposal shown in the bot can just as well be confirmed
    from the web chat (and survives a bot restart) — mirrors ``adapt_callback``'s
    already-DB-backed pattern for the EP-02/EP-13 proposals."""
    q = update.callback_query
    await q.answer()
    async with async_session_maker() as session:
        user = await users.get_by_chat_id(session, q.message.chat.id)
        if user is None or not (user.is_active and user.is_approved):
            await q.edit_message_text(_NOT_REGISTERED)
            return
        pending = await repository.pop_pending_plan_edit(session, user.id)
        logger.info(
            f"BOT plan confirm user={user.id} action={q.data} "
            + (f"ops={len(pending.get('ops') or [])} alt={len(pending.get('alt') or [])} "
               f"schedule={'yes' if pending.get('schedule') else 'no'} "
               f"away={pending.get('away') or '-'}" if pending else "no pending proposal"))
        if q.data == "plan_cancel":
            await q.edit_message_text("Скасовано. План без змін.")
            return
        # NF-34: the away period declared alongside the edit is part of THIS confirmation —
        # recorded even when the proposal carried no plan operations (a trip with nothing
        # to move is still a trip the coach must know about).
        away_saved = await away_db.apply_pending(session, user.id, pending)
        if (pending or {}).get("schedule"):
            await _apply_schedule_rebuild(q, session, user, pending["schedule"])
            return
        # plan_apply → the literal request; plan_apply_alt → the safer counter-proposal.
        ops_data = (pending or {}).get("alt" if q.data == "plan_apply_alt" else "ops")
        if not ops_data:
            await q.edit_message_text(
                f"✅ Записав відсутність: {away_mod.describe(away_saved)}."
                if away_saved else "Немає змін для застосування."
            )
            return
        plan_obj = await repository.get_active_plan(session, user.id)
        if plan_obj is None:
            await q.edit_message_text("Немає активної програми.")
            return
        affected = await repository.apply_plan_ops(
            session, plan_obj, [PlanOp(**o) for o in ops_data]
        )
        # Mirror just the edited sessions onto the Garmin calendar (best-effort — the
        # daily job reconciles anything missed; a Garmin outage never blocks the edit).
        if user.garmin_sync_enabled:
            try:
                async with user_runtime(session, user):
                    await plan_sync.resync_workouts(session, user.id, affected)
            except Exception:
                logger.exception(f"PLAN edit sync failed user={user.id}")
    tail = (f"\n📌 Відсутність: {away_mod.describe(away_saved)}" if away_saved else "")
    await q.edit_message_text(
        f"✅ Застосовано змін: {len(affected)}. /plan — переглянути.{tail}")


async def _apply_schedule_rebuild(q, session, user, schedule: dict) -> None:
    """The ✅ of a weekly-schedule change: regenerate the rest of the plan under it
    (``run_plan_rebuild`` — a real Opus call, only ever after this explicit tap), then
    reconcile the Garmin calendar. Inline like ``plan_extend_callback``: a Telegram
    callback has no gateway timeout to dodge."""
    await q.edit_message_text("⏳ Перебудовую план під новий розклад — це 1–2 хвилини…")
    try:
        async with user_runtime(session, user) as creds:
            res = await run_plan_rebuild(
                session, user_id=user.id, schedule=schedule, api_key=creds.anthropic_key)
            if user.garmin_sync_enabled:
                try:
                    await plan_sync.sync_plan_to_garmin(session, user.id)
                except Exception:
                    logger.exception(f"PLAN rebuild sync failed user={user.id}")
    except AnalystError as e:
        await q.edit_message_text(f"Не вдалось перебудувати план: {e}")
        return
    except (MFARequired, GarminAuthFailed):
        await q.edit_message_text(
            "Garmin потребує входу — заверши його в /settings і спробуй ще раз. "
            "План без змін.")
        return
    except Exception:
        logger.exception(f"PLAN rebuild failed user={user.id}")
        await q.edit_message_text("Не вдалось перебудувати план. Спробуй пізніше.")
        return
    lines = planschedule.confirmation_lines(schedule)[:1]
    text = (f"✅ План перебудовано: {lines[0] if lines else 'новий розклад'}. "
            f"Нових тренувань: {res['added']}. /plan — переглянути.")
    if res.get("summary"):
        text += "\n\n" + res["summary"]
    await q.edit_message_text(text)


async def adapt_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Confirm/reject a proposal from the adaptive-plan hooks (EP-02: weekly review or
    the morning nudge). Mirrors ``plan_callback`` but reads pending ops from bot_state
    (``PENDING_ADAPT_KEY``) since the proposal may have been sent by a background job,
    not a live chat turn."""
    q = update.callback_query
    await q.answer()
    async with async_session_maker() as session:
        user = await users.get_by_chat_id(session, q.message.chat.id)
        if user is None or not (user.is_active and user.is_approved):
            await q.edit_message_text(_NOT_REGISTERED)
            return
        pending_raw = await repository.get_state(session, user.id, PENDING_ADAPT_KEY)
        await repository.set_state(session, user.id, PENDING_ADAPT_KEY, "")  # single-use

        if q.data == "adapt_cancel":
            await q.edit_message_text("Відхилено. План без змін.")
            return
        if not pending_raw:
            await q.edit_message_text("Пропозиція вже неактуальна.")
            return
        pending = json.loads(pending_raw)
        ops_data = pending.get("alt" if q.data == "adapt_apply_alt" else "ops")
        if not ops_data:
            await q.edit_message_text("Немає змін для застосування.")
            return
        plan_obj = await repository.get_active_plan(session, user.id)
        if plan_obj is None:
            await q.edit_message_text("Немає активної програми.")
            return
        affected = await repository.apply_plan_ops(
            session, plan_obj, [PlanOp(**o) for o in ops_data]
        )
        if user.garmin_sync_enabled:
            try:
                async with user_runtime(session, user):
                    await plan_sync.resync_workouts(session, user.id, affected)
            except Exception:
                logger.exception(f"ADAPT sync failed user={user.id}")
    await q.edit_message_text(f"✅ Застосовано змін: {len(affected)}. /plan — переглянути.")


async def plan_extend_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Answer the morning "продовжити безстроковий план?" nudge (open-ended plans).
    ``planext:yes`` generates the next block on demand (a real Opus call — only ever after
    this explicit tap); ``planext:no`` snoozes the nudge for a few days. Idempotent against
    a stale button: ✅ re-checks the plan still needs extending before spending anything."""
    q = update.callback_query
    await q.answer()
    async with async_session_maker() as session:
        user = await users.get_by_chat_id(session, q.message.chat.id)
        if user is None or not (user.is_active and user.is_approved):
            await q.edit_message_text(_NOT_REGISTERED)
            return

        if q.data == "planext:no":
            until = (dt.date.today() + dt.timedelta(days=settings.PLAN_EXTEND_SNOOZE_DAYS))
            await repository.set_state(
                session, user.id, PLAN_EXTEND_SNOOZE_KEY, until.isoformat())
            await q.edit_message_text("Ок, поки що не чіпаю план. Нагадаю пізніше.")
            return

        # ✅ — re-verify the plan is still an open-ended one about to run out (guards against
        # a double tap / a stale button from a previous day after it was already extended).
        plan = await repository.get_active_plan(session, user.id)
        if plan is None or plan.target_date:
            await q.edit_message_text("Немає безстрокового плану для продовження.")
            return
        last = await repository.last_workout_date(session, plan.id)
        days_left = None
        if last:
            try:
                days_left = (dt.date.fromisoformat(last) - dt.date.today()).days
            except ValueError:
                days_left = None
        if days_left is not None and days_left > settings.PLAN_EXTEND_LEAD_DAYS:
            await q.edit_message_text("План уже продовжено — усе актуально. /plan.")
            return

        await q.edit_message_text("⏳ Генерую наступні тижні, це може зайняти хвилину…")
        try:
            async with user_runtime(session, user) as creds:
                if not creds.anthropic_key:
                    await q.edit_message_text("Немає Anthropic-ключа — не можу згенерувати.")
                    return
                extended = await run_plan_extension(
                    session, user_id=user.id, api_key=creds.anthropic_key)
                if extended is not None and user.garmin_sync_enabled:
                    try:
                        await plan_sync.sync_plan_to_garmin(session, user.id)
                    except Exception:
                        logger.exception(f"PLAN extend sync failed user={user.id}")
        except AnalystError as e:
            await q.edit_message_text(f"Не вдалось продовжити план: {e}")
            return
        except Exception:
            logger.exception(f"PLAN extend failed user={user.id}")
            await q.edit_message_text("Не вдалось продовжити план. Спробуй пізніше.")
            return
    await q.edit_message_text("✅ Додав наступні тижні до плану. /plan — переглянути.")


async def sickness_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Answer the NF-18 auto-sickness question ("схоже, ти вибув із графіка — перебудувати
    блок?"). ``sick:yes:<n>`` runs the same ``run_sick_check`` as ``/sick`` (the one paid
    call of the feature, only ever after this explicit tap) with the detected missed streak
    as ``days_missed``, then hands the result to the normal plan-edit confirm flow;
    ``sick:no`` snoozes the question for SICKNESS_GUARD_DAYS. Idempotent against a stale
    button: a rebuild proposal already awaiting confirmation short-circuits."""
    from app.analysis.service import run_sick_check
    from app.garmin.credentials import load_credentials

    q = update.callback_query
    await q.answer()
    parts = (q.data or "").split(":")
    days_missed = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    async with async_session_maker() as session:
        user = await users.get_by_chat_id(session, q.message.chat.id)
        if user is None or not (user.is_active and user.is_approved):
            await q.edit_message_text(_NOT_REGISTERED)
            return

        today = user_today(user).isoformat()
        if len(parts) > 1 and parts[1] == "no":
            await repository.set_state(session, user.id, SICKNESS_WARNED_KEY, today)
            await q.edit_message_text(
                "Ок, не чіпаю план. Якщо все ж захочеш перебудувати блок — /sick.")
            return

        if await repository.get_pending_plan_edit(session, user.id):
            await q.edit_message_text("Пропозиція вже чекає на підтвердження.")
            return

        await q.edit_message_text("⏳ Перебудовую блок у щадному режимі…")
        creds = load_credentials(user)
        try:
            plan, edit = await run_sick_check(
                session, user_id=user.id, days_missed=days_missed,
                api_key=creds.anthropic_key,
            )
        except AnalystError as e:
            logger.error(f"ANALYST {e}")
            await q.edit_message_text(str(e))
            return
        if plan is None:
            await q.edit_message_text("Немає активної програми.")
            return
        if edit is None or not edit.operations:
            await q.edit_message_text(edit.summary if edit else "Перебудовувати нічого.")
            return
        sent = await ctx.bot.send_message(
            q.message.chat.id,
            "🤒 Пропоную перебудову:\n\n" + edit.summary + PROPOSAL_HINT,
            reply_markup=_sick_keyboard(),
        )
        await _store_sick_proposal(session, user.id, edit, days_missed, sent)
    logger.info(f"SICKNESS rebuild proposed user={user.id} days_missed={days_missed}")


# ---------- RETURN TO RUN (NF-30) ----------

# The state key lives in app.returntorun so the web (UI-05) can read the same blob
# without importing the bot.
RETURN_STATE_KEY = returntorun_mod.STATE_KEY
RETURN_WARNED_KEY = "rtr_warned"     # last time we offered it — the RETURN_GUARD_DAYS snooze

# The one-tap pain scale after a protocol session. Four buttons rather than eleven: the
# decision only needs "within 2/10 or not", and a scale nobody taps produces no data at all.
RETURN_PAIN_CHOICES = ((0, "0 — нема"), (2, "1-2 — ледь"),
                       (4, "3-5 — помітно"), (7, "6+ — сильно"))


def return_pain_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=f"rtrpain:{value}")]
        for value, label in RETURN_PAIN_CHOICES
    ])


async def load_return_state(session, user_id: int) -> Optional[dict]:
    raw = await repository.get_state(session, user_id, RETURN_STATE_KEY)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


async def save_return_state(session, user_id: int, state: dict) -> None:
    await repository.set_state(session, user_id, RETURN_STATE_KEY,
                               json.dumps(state, ensure_ascii=False))


async def schedule_return_session(session, user, state: dict, date_iso: str) -> None:
    """Write the current rung as an ordinary ``PlannedWorkout`` on ``date_iso``.

    An ordinary session on purpose: the plan view, the Garmin push (walk/run is just
    structured interval steps) and the EP-01 matcher all work on it unchanged — the protocol
    needs no parallel machinery, only its own progression rule."""
    from app import returntorun

    plan = await repository.get_active_plan(session, user.id)
    if plan is None:
        return
    step = returntorun.step_by_number(state.get("step", 1))
    if not step:
        return
    existing = await repository.workout_on_date(session, plan.id, date_iso)
    if existing is not None and (existing.description or "").startswith("Крок "):
        return   # already scheduled for that day — idempotent
    await repository.append_workouts(session, plan, [SimpleNamespace(
        date=date_iso, week=None, type="easy", dist_km=None,
        description=f"Крок {step['n']}/{returntorun.LAST_STEP}: {step['label']}",
        steps=returntorun.session_steps(step),
    )])


@bot_command
async def pain_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE, session, user):
    """/pain [зона] — report pain explicitly and get the return-to-run offer (NF-30).

    The automatic trigger needs pain on several runs; this is the "it hurts NOW" entry that
    the ticket asks for. Still an offer, never an automatic start: the person decides."""
    from app import returntorun

    note = " ".join(ctx.args).strip() if ctx.args else ""
    logger.info("CMD /pain")
    if not settings.RETURN_TO_RUN:
        await update.message.reply_text("Протокол повернення вимкнено в налаштуваннях.")
        return
    state = await load_return_state(session, user.id)
    if returntorun.is_active(state):
        await update.message.reply_text(returntorun.step_text(state))
        return
    last = await repository.get_last_activity(session, user.id)
    if last is not None:
        await repository.set_subjective(session, user.id, last.id, pain=True,
                                        note=note or None)
    trigger = {"pain_runs": 1, "window": 1, "note": note or None}
    await update.message.reply_text(
        returntorun.offer_text(trigger),
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Веди мене", callback_data="rtr:yes"),
            InlineKeyboardButton("❌ Не треба", callback_data="rtr:no"),
        ]]),
    )


async def return_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Answer the return-to-run offer. ``rtr:yes`` pauses the plan and schedules the first
    rung; ``rtr:no`` snoozes for RETURN_GUARD_DAYS and changes nothing at all (an AC — a
    declined offer must not touch the plan)."""
    from app import returntorun

    q = update.callback_query
    await q.answer()
    async with async_session_maker() as session:
        user = await users.get_by_chat_id(session, q.message.chat.id)
        if user is None or not (user.is_active and user.is_approved):
            await q.edit_message_text(_NOT_REGISTERED)
            return
        today = user_today(user)
        await repository.set_state(session, user.id, RETURN_WARNED_KEY, today.isoformat())
        if (q.data or "").endswith(":no"):
            await session.commit()
            await q.edit_message_text(
                "Ок, нічого не міняю. Якщо передумаєш — /pain.")
            return

        state = returntorun.start(today)
        await save_return_state(session, user.id, state)
        plan = await repository.get_active_plan(session, user.id)
        if plan is not None:
            await repository.set_plan_paused(session, plan, True)
            await schedule_return_session(session, user, state, today.isoformat())
        await session.commit()
        paused_note = ("Твій план поставлено на паузу — він нікуди не дівається, "
                       "повернемось до нього після протоколу.\n\n") if plan else ""
        await q.edit_message_text(paused_note + returntorun.step_text(state))
    logger.info(f"RETURN protocol started user={user.id}")


async def return_pain_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """One tap on the post-session pain scale moves the ladder (or stops it). Zero LLM —
    the whole progression is deterministic (an AC)."""
    from app import returntorun

    q = update.callback_query
    await q.answer()
    try:
        pain = float((q.data or "").split(":")[1])
    except (IndexError, ValueError):
        return
    async with async_session_maker() as session:
        user = await users.get_by_chat_id(session, q.message.chat.id)
        if user is None or not (user.is_active and user.is_approved):
            await q.edit_message_text(_NOT_REGISTERED)
            return
        state = await load_return_state(session, user.id)
        if not returntorun.is_active(state):
            await q.edit_message_text("Протокол уже не активний.")
            return
        today = user_today(user)
        state = returntorun.advance(state, pain, today=today)
        await save_return_state(session, user.id, state)
        if state.get("status") == "active":
            await schedule_return_session(
                session, user, state, (today + dt.timedelta(days=2)).isoformat())
        elif state.get("status") == "done":
            plan = await repository.get_active_plan(session, user.id)
            if plan is not None:
                await repository.set_plan_paused(session, plan, False)
        await session.commit()
        await q.edit_message_text(
            returntorun.outcome_text(state) or returntorun.step_text(state))
    logger.info(f"RETURN step user={user.id} pain={pain} → {state.get('outcome')} "
                f"step={state.get('step')}")


# ---------- TEST JOB ----------

async def test_job(ctx: ContextTypes.DEFAULT_TYPE):
    # Runs the exact morning-report path (weather included), same as the scheduled job.
    from bot.jobs import _main_bot_ctx, force_morning_for_user

    user_id = ctx.job.data["user_id"]
    async with async_session_maker() as session:
        user = await session.get(User, user_id)
        if user is None:
            return
        await force_morning_for_user(_main_bot_ctx(ctx), session, user)


async def test_on(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        data = {"user_id": user.id, "chat_id": update.effective_chat.id}
    for j in ctx.job_queue.get_jobs_by_name("test"):
        j.schedule_removal()
    minutes = int(ctx.args[0]) if ctx.args and ctx.args[0].isdigit() else 2
    ctx.job_queue.run_repeating(test_job, interval=minutes * 60, first=5, name="test", data=data)
    logger.info(f"CMD /test_on {minutes}")
    await update.message.reply_text(f"🧪 Тестова джоба: кожні {minutes} хв (перша через 5 сек).")


async def test_off(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    removed = 0
    for j in ctx.job_queue.get_jobs_by_name("test"):
        j.schedule_removal()
        removed += 1
    logger.info(f"CMD /test_off removed={removed}")
    await update.message.reply_text(f"🧪 Тестову джобу вимкнено (знято {removed}).")


async def test_morning(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Force the real morning report now (weather included), bypassing the time window
    and once-a-day guard — without consuming today's guard, so the scheduled one still fires.
    With an argument (``/test_morning <id_or_email>``) targets any user, not just the
    caller (admin bot only) — the report is sent to that user's own chat, not the caller's."""
    from bot.jobs import _main_bot_ctx, force_morning_for_user

    logger.info(f"CMD /test_morning args={ctx.args}")
    async with async_session_maker() as session:
        if ctx.args:
            user = await _resolve_target_user(update, session, ctx.args[0])
            if user is None:
                return
            if not user.telegram_chat_id:
                await update.message.reply_text(f"🧪 У '{ctx.args[0]}' немає telegram_chat_id.")
                return
        else:
            user = await _resolve_user(update, session)
            if user is None:
                return
        await update.message.reply_text(f"🧪 Генерую ранковий звіт для {user.email}…")
        await force_morning_for_user(_main_bot_ctx(ctx), session, user)


async def test_digest(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Force the weekly digest now (no once-a-week guard), so a test exercises the exact
    digest path without consuming the week's guard. Hidden debug command (EP-07)."""
    from bot.jobs import _main_bot_ctx, force_digest_for_user

    logger.info("CMD /test_digest")
    await update.message.reply_text("🧪 Генерую тижневий підсумок…")
    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        await force_digest_for_user(_main_bot_ctx(ctx), session, user)


async def deploy(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Admin-only (OPS-03): propose a git pull + service restart, confirmed via inline
    buttons since the restart kills the very process handling this update."""
    logger.info("CMD /deploy")
    async with async_session_maker() as session:
        user = await _resolve_user(update, session)
        if user is None:
            return
        if not user.is_admin:
            await update.message.reply_text("Ця команда лише для адмінів.")
            return
    if not settings.DEPLOY_ENABLED:
        await update.message.reply_text(
            "Деплой з бота вимкнений (DEPLOY_ENABLED=false у .env)."
        )
        return
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Так, деплой", callback_data="deploy:yes"),
        InlineKeyboardButton("❌ Скасувати", callback_data="deploy:no"),
    ]])
    await update.message.reply_text(
        "🚀 Задеплоїти зараз? git pull + міграція БД (з бекапом) + перезапуск "
        "garmin-bot і garmin-web.",
        reply_markup=kb,
    )


def _fmt_deploy_failure(label: str, result: "deploy_ops.CommandResult") -> str:
    # A denied sudo call can produce an empty pipe (the rejection goes to the syslog
    # auth log, not this process' stdout/stderr) — always show the return code so the
    # message never looks silently truncated. See journalctl -t sudo on the host.
    body = result.output[-1500:] or "(порожній вивід — див. `journalctl -t sudo` на хості)"
    return f"❌ {label} (код {result.returncode}):\n{body}"


async def deploy_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data == "deploy:no":
        await q.edit_message_text("Скасовано.")
        return
    async with async_session_maker() as session:
        user = await users.get_by_chat_id(session, q.message.chat.id)
        if user is None or not (user.is_active and user.is_approved):
            await q.edit_message_text(_NOT_REGISTERED)
            return
        if not user.is_admin:
            await q.edit_message_text("Ця команда лише для адмінів.")
            return
    await q.edit_message_text("⏳ git pull…")
    pull = await deploy_ops.git_pull()
    if not pull.ok:
        await q.message.reply_text(_fmt_deploy_failure("git pull провалився", pull))
        return
    await q.message.reply_text(f"📥 {pull.output[-1500:] or '(без змін)'}")
    # Between the new code and the restart: migrate, with a rollback copy taken first when
    # anything is pending (OPS-02). Done here, not left to restart_services.sh, so a failed
    # backup is visible to whoever pressed the button instead of only in the journal — and
    # so a deploy that must not proceed stops here, with the old code still serving.
    migrate = await deploy_ops.migrate()
    if not migrate.ok:
        await q.message.reply_text(_fmt_deploy_failure("Міграція не виконана", migrate))
        return
    await q.message.reply_text(f"🗃 {migrate.output[-1500:] or '(без міграцій)'}")
    await q.message.reply_text("🔄 Перезапускаю сервіси…")
    restart = await deploy_ops.restart_services()
    if not restart.ok:
        await q.message.reply_text(_fmt_deploy_failure("Перезапуск не вдався", restart))
        return
    # restart_services runs the actual systemctl call inside its own transient systemd
    # unit (app.deploy docstring), so — unlike a direct child of this process — this
    # confirmation is NOT racing garmin-bot's own restart: it reliably means the job was
    # queued, not a guess made before this process might get killed.
    await q.message.reply_text("✅ Рестарт запущено.")


# ---------- ERROR HANDLER ----------

# PTB's polling loop retries a dropped ``getUpdates`` forever (1s backoff, capped at 30s),
# so ONE network error there is the system working, not news. But app.core.alerts mirrors
# WARNING+ to the admin chat, so every hiccup on the Pi's link — a reset long-poll socket
# arrives as a bare `httpx.ReadError` with no message at all — paged the owner about a blip
# the retry had already absorbed. Same call as the weather retries: only a run of them that
# keeps failing is an outage worth waking up for.
#
# ``Conflict`` ("terminated by other getUpdates request") belongs here too. When the Pi's
# link drops mid long-poll, Telegram still holds the dead request; the reconnecting poll
# is a second one on the same token and is refused until the old one times out — the bot
# conflicting with its own ghost, once per process (main + admin bot → two 🛑 at the same
# second). A real second instance on the token conflicts on every poll, i.e. a streak.
_NET_WARN_AFTER_S = 120.0     # a streak still going this long has stopped being a blip
_NET_STREAK_GAP_S = 300.0     # a quiet gap this long means polling recovered — count afresh
# None, not 0.0: ``monotonic``'s epoch is arbitrary and starts near zero on a fresh
# container, so a zero seed reads as a streak already minutes old — the first blip warns.
_net_streak: dict[str, "float | None"] = {"first": None, "last": None}


def _log_network_error(err: Exception, *, polling: bool) -> None:
    """Log a Telegram network error at the level it deserves.

    ``polling`` marks the ones PTB raises from its own retry loop (no update, no job): those
    cost nothing and heal themselves. A network error while handling an update or running a
    job is the opposite — a reply or a report that did NOT get delivered — so it always warns.
    """
    text = f"{type(err).__name__}: {err}"
    if not polling:
        logger.warning(f"TG network: {text}")
        return
    now = time.monotonic()
    last = _net_streak["last"]
    if last is None or now - last > _NET_STREAK_GAP_S:
        _net_streak["first"] = now
    _net_streak["last"] = now
    if now - _net_streak["first"] >= _NET_WARN_AFTER_S:
        # Deliberately the same text on every retry: app.core.alerts dedupes identical
        # messages for 5 min, so an ongoing outage nags at that rate rather than once per
        # attempt. Anything varying here (an elapsed count) would defeat the dedup.
        logger.warning(f"TG polling down: {text}")
    else:
        logger.info(f"TG network: {text} — polling retry")


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    err = ctx.error
    if isinstance(err, (NetworkError, TimedOut, Conflict)):
        _log_network_error(
            err, polling=update is None and getattr(ctx, "job", None) is None)
    elif isinstance(err, MFARequired):
        logger.warning(f"MFA required user={err.user_id}")
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(MFA_REQUIRED_MSG)
    elif isinstance(err, GarminAuthFailed):
        logger.warning(f"Garmin creds invalid user={err.user_id}")
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(GARMIN_AUTH_INVALID_MSG)
    else:
        logger.exception("Unhandled bot error", exc_info=err)
    # A failed inline-button tap (plan/adapt/checkin callbacks) otherwise leaves the
    # button visibly stuck — the user taps and, from their side, nothing happens. Best
    # effort: pop a toast so they know the tap failed and to retry, instead of silence.
    cbq = getattr(update, "callback_query", None) if isinstance(update, Update) else None
    if cbq is not None:
        try:
            await cbq.answer("Сталася помилка, спробуй ще раз.", show_alert=False)
        except Exception:
            pass

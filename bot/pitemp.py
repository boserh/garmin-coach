"""Admin-bot ``/temp``, ``/temp_on``, ``/temp_off``, ``/temp_chart``: Raspberry Pi
temperature readout, optional periodic reports to the chat that asked, and a history
chart drawn by rrdtool from collectd's RRDs (``deploy/collectd/collectd.conf``).

Wired by ``bot.admin_main`` only, so access control is that bot's owner gate
(``_owner_only``, group -1) — nothing here re-implements authorization.

State: one ``bot_state`` row per chat (key ``pitemp:<chat_id>``, value ``on``/``off``)
under the account that chat is linked to, so an enabled report survives a restart;
``restore_temp_jobs`` re-schedules every ``on`` row from the admin bot's ``post_init``.
The JobQueue job (named the same as the key) is what de-duplicates ``/temp_on``.

Reading the sensors spawns ``vcgencmd`` and touches sysfs, so it runs in a worker
thread (``asyncio.to_thread``) — the event loop never waits on it. The periodic job
swallows and logs any failure, so one failed send never unschedules the job.
"""
import asyncio
import datetime as dt
import functools
import logging
from pathlib import Path
from typing import List

from sqlalchemy import select
from telegram import Update
from telegram.ext import ContextTypes, JobQueue

from app import pitemp
from app.core.config import settings
from app.db import users
from app.db.base import async_session_maker
from app.db.models import BotState
from app.garmin import repository
from bot.handlers import TZ

logger = logging.getLogger("bot")

STATE_PREFIX = "pitemp:"
ON, OFF = "on", "off"


def _key(chat_id: int) -> str:
    return f"{STATE_PREFIX}{chat_id}"


def interval_minutes() -> int:
    return max(1, int(settings.PI_TEMP_INTERVAL_MIN))


async def current_report() -> str:
    """The /temp text, read off the event loop."""
    now = dt.datetime.now(TZ)
    return await asyncio.to_thread(pitemp.build_report, now)


def schedule(job_queue: JobQueue, chat_id: int) -> bool:
    """Start the periodic report for ``chat_id``; False if one is already running."""
    if job_queue.get_jobs_by_name(_key(chat_id)):
        return False
    seconds = interval_minutes() * 60
    job_queue.run_repeating(
        temp_job, interval=seconds, first=seconds, name=_key(chat_id), chat_id=chat_id,
    )
    return True


def unschedule(job_queue: JobQueue, chat_id: int) -> int:
    jobs = job_queue.get_jobs_by_name(_key(chat_id))
    for j in jobs:
        j.schedule_removal()
    return len(jobs)


async def temp_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Periodic tick. Never raises: a failed read/send is logged and the job lives on."""
    chat_id = ctx.job.chat_id
    try:
        text = await current_report()
        await ctx.bot.send_message(chat_id=chat_id, text=text)
    except Exception:
        logger.exception("PITEMP report to chat=%s failed", chat_id)


async def temp(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    logger.info("CMD /temp chat=%s", update.effective_chat.id)
    try:
        text = await current_report()
    except Exception as e:  # build_report degrades per line; this is belt and braces
        logger.exception("PITEMP /temp failed")
        text = f"❌ Не вдалося зчитати стан Raspberry Pi: {e}"
    await update.effective_message.reply_text(text)


async def _set_chat_state(chat_id: int, value: str) -> "str | None":
    """Persist ``value`` for this chat; returns the previous value, or raises LookupError
    when the chat is linked to no account (bot_state rows are per user)."""
    async with async_session_maker() as session:
        user = await users.get_by_chat_id(session, chat_id)
        if user is None:
            raise LookupError(chat_id)
        prev = await repository.get_state(session, user.id, _key(chat_id))
        if prev != value:
            await repository.set_state(session, user.id, _key(chat_id), value)
        return prev


_UNLINKED_MSG = "⚠️ Цей чат не прив'язаний до жодного акаунта — немає де зберегти стан."


async def temp_on(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    minutes = interval_minutes()
    logger.info("CMD /temp_on chat=%s", chat_id)
    if ctx.job_queue.get_jobs_by_name(_key(chat_id)):
        await update.effective_message.reply_text(
            f"🌡 Автозвіти вже увімкнені (кожні {minutes} хв).")
        return
    try:
        await _set_chat_state(chat_id, ON)
    except LookupError:
        await update.effective_message.reply_text(_UNLINKED_MSG)
        return
    schedule(ctx.job_queue, chat_id)
    await update.effective_message.reply_text(
        f"🌡 Автозвіти температури увімкнено: кожні {minutes} хв. Вимкнути — /temp_off.")


async def temp_off(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    logger.info("CMD /temp_off chat=%s", chat_id)
    removed = unschedule(ctx.job_queue, chat_id)
    try:
        prev = await _set_chat_state(chat_id, OFF)
    except LookupError:
        prev = None
    if not removed and prev != ON:
        await update.effective_message.reply_text("🌡 Автозвіти й так не були увімкнені.")
        return
    await update.effective_message.reply_text("🌡 Автозвіти температури вимкнено.")


async def enabled_chats(session) -> List[int]:
    rows = (
        await session.execute(
            select(BotState.key).where(
                BotState.key.like(f"{STATE_PREFIX}%"), BotState.value == ON,
            )
        )
    ).scalars().all()
    chats = []
    for key in rows:
        try:
            chats.append(int(key[len(STATE_PREFIX):]))
        except ValueError:
            logger.warning("PITEMP ignoring malformed state key %r", key)
    return chats


async def restore_temp_jobs(job_queue: JobQueue) -> int:
    """Re-schedule periodic reports for every chat persisted as ``on``. Returns how many."""
    async with async_session_maker() as session:
        chats = await enabled_chats(session)
    restored = sum(1 for chat_id in chats if schedule(job_queue, chat_id))
    if restored:
        logger.info("PITEMP restored %d periodic report(s), every %d min",
                    restored, interval_minutes())
    return restored


CHART_DEFAULT_HOURS = 6
_CHART_USAGE = (
    f"Використання: /temp_chart [години 1–{pitemp.CHART_MAX_HOURS}], "
    f"за замовчуванням {CHART_DEFAULT_HOURS}."
)


async def temp_chart(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """PNG of the last N hours (default 6). The history is collectd's, not ours."""
    msg = update.effective_message
    args = getattr(ctx, "args", None) or []
    logger.info("CMD /temp_chart chat=%s args=%s", update.effective_chat.id, args)
    hours = CHART_DEFAULT_HOURS
    if args:
        try:
            hours = int(args[0])
        except ValueError:
            await msg.reply_text(_CHART_USAGE)
            return
        if not 1 <= hours <= pitemp.CHART_MAX_HOURS:
            await msg.reply_text(_CHART_USAGE)
            return
    run = functools.partial(pitemp.run_binary, tz=str(TZ))
    try:
        png = await asyncio.to_thread(
            pitemp.render_chart, hours, Path(settings.PI_TEMP_RRD_DIR), run, tz=str(TZ))
    except pitemp.ChartError as e:
        await msg.reply_text(f"📉 {e}")
        return
    except Exception as e:
        logger.exception("PITEMP /temp_chart failed")
        await msg.reply_text(f"❌ Не вдалося побудувати графік: {e}")
        return
    await msg.reply_photo(photo=png, caption=f"🌡 Температура Pi за останні {hours} год")

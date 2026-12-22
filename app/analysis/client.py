"""Anthropic client pool, model/pricing config, cost accounting and error mapping.

The single place that talks to the Anthropic SDK. Everything cost- or model-related
lives here: the per-key client cache (``_get_client``), the price table (``PRICES``),
the ``CallStats`` accounting record, the user-facing ``AnalystError`` + status mapping,
the dedicated Claude thread pool (``_run_claude``), and the shared ``_complete`` helper
that turns one ``messages.create`` into ``(text, stats)``.

Split out of the old flat ``analysis.service`` (CODE-01). Importing this module never
requires a key — the client is built lazily on first use.
"""
import asyncio
import json
import logging
import os
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from app.core.config import settings
from app.core.demo import DEMO_DISABLED_MSG, IS_DEMO
from app.core.impersonate import IMPERSONATE_DISABLED_MSG, IMPERSONATING

logger = logging.getLogger("claude")
warnings.filterwarnings("ignore", message="urllib3 v2 only supports OpenSSL")

PRICES = {
    # Anthropic list prices (platform.claude.com/docs/en/about-claude/models/overview),
    # $/1M in/out. Superseded models stay listed so an old id is never priced at zero.
    "claude-sonnet-5-6": (2.0, 10.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-6":   (4.0, 20.0),
    "claude-opus-5-5":   (4.0, 20.0),
    "claude-fable-5-2":  (8.0, 40.0),   # 2× Opus 5.6
    "claude-sonnet-5":   (2.0, 10.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-opus-4-8":   (5.0, 25.0),
    "claude-fable-5":    (10.0, 50.0),
}
SONNET_5_6 = "claude-sonnet-5-6"
SONNET_5_5 = "claude-sonnet-5-5"   # the rollback: point the MODEL_* lines back at it
OPUS_5_6 = "claude-opus-5-6"
FABLE_5_2 = "claude-fable-5-2"

MODEL_DAILY = SONNET_5_6       # daily report: small, mechanical → Sonnet
MODEL_DEEP = OPUS_5_6        # deep-dive analysis: reasoning-heavy + rare → Opus
MODEL_ASK = SONNET_5_6         # follow-up Q&A: cheap, grounded in recent reports
MODEL_ACTIVITY = SONNET_5_6    # single-activity analysis (/activity)
MODEL_DIGEST = SONNET_5_6      # weekly digest (EP-07): compact payload, once/week
MODEL_COMPARE = SONNET_5_6     # compare-past-self (NF-06): narrate two windows, on request
MODEL_WRAPPED = OPUS_5_6     # quarterly/yearly Wrapped (NF-07): one aesthetic longread, rare
MODEL_INSIGHTS = SONNET_5_6    # correlation insight (NF-02): narrate found associations, monthly
MODEL_INJURY = SONNET_5_6      # injury-radar advisory (NF-04): narrate signals, rare
MODEL_HEALTH = SONNET_5_6      # health-alert advisory (EP-08): narrate recovery anomalies, rare
MODEL_PLAN_GEN = OPUS_5_6    # plan generation default: reasoning-heavy + rare → Opus
MODEL_PLAN_GEN_ALT = FABLE_5_2 # alternative plan-gen engine (form toggle)
MODEL_PLAN = SONNET_5_6        # plan edits (/plan <text>): small, mechanical → Sonnet
MODEL_RACE = OPUS_5_6        # race pack (EP-05): reasoning-heavy synthesis, once per race
MODEL_RACE_DEBRIEF = SONNET_5_6  # post-race debrief (NF-23): our engine did the maths, Sonnet
                               # only narrates it — ~$0.02, a few times a year
MODEL_PROFILE = SONNET_5_6     # coach-memory weekly pass (EP-18 ph2): a small JSON delta,
                             # once a week — ~$0.03/month
MODEL_CHECKUP = SONNET_5_6     # health-checkup interpretation: small, on explicit user request
MODEL_SUPPLEMENTS = SONNET_5_6 # supplement → lab-monitoring advice: small, on explicit user request
MODEL_CHECKUP_OCR = SONNET_5_6 # lab-report photo/PDF → structured checkup: vision, on upload

# Which models the plan-setup form may pick from, keyed by the form's short slug.
PLAN_GEN_MODELS = {"opus": MODEL_PLAN_GEN, "fable": MODEL_PLAN_GEN_ALT}


def resolve_plan_model(slug: Optional[str]) -> str:
    """Map the form's model slug ('opus'/'fable') to a real model id; default Opus."""
    return PLAN_GEN_MODELS.get((slug or "").lower(), MODEL_PLAN_GEN)

# Models that think on every request: they reject ``thinking: disabled`` with a 400, and
# effort is the only control over depth. Thinking counts toward ``max_tokens``, so a call on
# one of these needs a budget with room for it on top of the reply itself.
ALWAYS_THINKING = frozenset({
    SONNET_5_6, OPUS_5_6, FABLE_5_2, "claude-opus-5-5", "claude-fable-5"})

EFFORT_DEFAULT = "medium"
EFFORT_PLAN = "high"         # plan generation: constraint-heavy and rare

NARRATIVE_MAX_TOKENS = 8000  # short text from an always-thinking model (deep/wrapped/race)
PLAN_GEN_MAX_TOKENS = 32000  # a whole program as JSON, plus the thinking behind it

# The SDK refuses a non-streaming request it expects to run past 10 minutes (~21k output
# tokens), so anything above this goes out as a stream even with nobody watching.
STREAM_ABOVE_TOKENS = 20000


# Room added on top of a Sonnet call's reply budget for the thinking 5.6 cannot switch off.
# The budgets at the call sites stay what they always were: the size of the reply.
SONNET_THINKING_TOKENS = 8000
EFFORT_SONNET = "low"        # these calls narrate numbers we already computed


def thinking_kwargs(model: str, effort: str = EFFORT_DEFAULT) -> dict:
    """The thinking/effort part of a request, which every model generation spells its own way.

    Always-thinking models get an effort level; Sonnet 5.6 is one of them and always runs on
    ``low``. Earlier Sonnets run without thinking: ``between_tools`` on 5.5 (which rejects
    ``disabled``), ``disabled`` before it. Effort travels in ``extra_body`` because a deploy
    does not upgrade packages, and an older SDK rejects an unknown ``output_config``."""
    if model == SONNET_5_6:
        effort = EFFORT_SONNET
    if model in ALWAYS_THINKING:
        return {"extra_body": {"output_config": {"effort": effort}}}
    if model == SONNET_5_5:
        return {"thinking": {"type": "between_tools"}}
    return {"thinking": {"type": "disabled"}}


def token_budget(model: str, reply_tokens: int) -> int:
    """``max_tokens`` for a reply of up to ``reply_tokens``: on Sonnet 5.6 thinking spends the
    same budget, and a 600-token advisory would come back empty."""
    return reply_tokens + (SONNET_THINKING_TOKENS if model == SONNET_5_6 else 0)


class AnalystError(Exception):
    """User-facing analysis error (its text is shown in Telegram / the API)."""


def _status_error(e) -> "AnalystError":
    """Map an Anthropic APIStatusError to a user-facing AnalystError."""
    status = getattr(e, "status_code", None)
    body = str(getattr(e, "message", e)).lower()
    if status == 400 and "credit balance is too low" in body:
        return AnalystError(
            "❗️ Закінчились кредити Anthropic API.\n"
            "Поповни баланс на console.anthropic.com → Billing і повтори запит."
        )
    if status == 429:
        return AnalystError("⏳ Ліміт запитів перевищено. Спробуй за хвилину.")
    if status == 401:
        return AnalystError("🔑 Невірний або відсутній ANTHROPIC_API_KEY.")
    if status == 529:
        return AnalystError("🛠 Сервіс Anthropic тимчасово перевантажений. Спробуй пізніше.")
    logger.error(f"CLAUDE ERR {status}: {body[:150]}")
    return AnalystError(f"Помилка API ({status}): {body[:200]}")


_clients: dict = {}


def _get_client(api_key: Optional[str] = None):
    """Lazily build (and cache per key) an Anthropic client, so importing this
    module never requires a key. ``api_key`` is the per-user key; it falls back to
    the global .env key for the legacy single-user path.

    The demo account's kill switch (``app.core.demo.IS_DEMO``) is checked FIRST, before
    that fallback — a demo user has no ``anthropic_key_enc`` of its own, and without this
    check it would silently inherit the operator's real global key and make a real paid
    call the moment a router guard was missed. An admin-impersonated session
    (``app.core.impersonate``) is refused for the mirror-image reason: there the key IS
    the user's, and support looking at an account must not bill them for it."""
    if IS_DEMO.get():
        raise AnalystError(DEMO_DISABLED_MSG)
    if IMPERSONATING.get():
        raise AnalystError(IMPERSONATE_DISABLED_MSG)
    key = api_key or settings.ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise AnalystError("🔑 Невірний або відсутній ANTHROPIC_API_KEY.")
    client = _clients.get(key)
    if client is None:
        from anthropic import Anthropic

        client = _clients[key] = Anthropic(api_key=key)
    return client


# Claude calls run on their OWN small thread pool (PERF-04b), kept separate from
# the shared anyio threadpool that Garmin logins/fetches and DB work use. An LLM
# call holds its thread for seconds; if it shared the ~40-thread anyio pool, a
# burst of reports could starve the pool that fast Garmin fetches need, so quick
# operations would queue behind slow ones. A handful of workers is plenty for a
# personal deployment (concurrency here is also bounded by Anthropic rate limits).
_claude_executor = ThreadPoolExecutor(
    max_workers=max(1, settings.CLAUDE_MAX_WORKERS), thread_name_prefix="claude"
)


async def _run_claude(fn, *args, session, user_id=None):
    """Run a blocking ``*_with_stats`` Claude call on the dedicated pool.

    Drop-in for ``run_in_threadpool`` on the LLM path so it no longer competes
    with Garmin work for anyio's threads. The Claude functions take positional
    args only (no ContextVar dependency — unlike the Garmin provider path), so a
    bare ``run_in_executor`` is enough.

    OPS-11: this is also the budget checkpoint. Every ``*_with_stats`` call in the app
    goes through here, so enforcing once here covers all of them — and ``session`` is
    keyword-**required** on purpose, so a future call path that forgets it fails loudly
    at the call site instead of quietly slipping past the ceiling. A dedup-cache hit
    never reaches this function, which is exactly right: a free answer must not be
    counted or blocked."""
    from app.analysis import budget

    await budget.enforce(session, user_id)
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(_claude_executor, fn, *args)
    # Fold the just-billed cost into the memoised totals so a burst inside one TTL window
    # still sees itself accumulate. Every *_with_stats returns (value, CallStats).
    if isinstance(result, tuple) and len(result) == 2:
        budget.note_spend(user_id, getattr(result[1], "cost_usd", 0.0) or 0.0)
    return result


def _send(client, kwargs: dict, on_text: Optional[Callable[[str], None]] = None):
    """The one place a request goes out: ``messages.create``, or the same request through
    ``messages.stream`` when a live page is watching (``on_text``) or the output budget is
    past ``STREAM_ABOVE_TOKENS``. Each text delta goes to ``on_text`` as it arrives, and the
    SDK's accumulated final message comes back. Either way the caller gets the same message
    object, so usage accounting, error mapping and parsing don't know the difference.
    ``on_text`` runs on the Claude worker thread — it must be thread-safe
    (``livejobs.Job.emit_threadsafe``)."""
    if on_text is None and kwargs["max_tokens"] <= STREAM_ABOVE_TOKENS:
        return client.messages.create(**kwargs)
    with client.messages.stream(**kwargs) as stream:
        if on_text is not None:
            for text in stream.text_stream:
                on_text(text)
        return stream.get_final_message()


@dataclass
class CallStats:
    kind: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    ok: bool = True
    cached: bool = False
    error: Optional[str] = None
    # Why the reply ended ("end_turn", "max_tokens", …) — lets a JSON caller tell a reply
    # cut off by the token budget from one that is simply malformed.
    stop_reason: Optional[str] = None


def _complete(model: str, system: str, user_content: dict, kind: str,
              api_key: Optional[str], max_tokens: int = 1200,
              on_text: Optional[Callable[[str], None]] = None,
              effort: str = EFFORT_DEFAULT) -> Tuple[str, CallStats]:
    """One Claude completion → (text, stats). Centralises usage accounting + error
    mapping (used by the plan calls; the older report calls keep their inline copies).
    ``on_text`` streams it to a live page — see ``_send``. ``effort`` only reaches models
    that always think — see ``thinking_kwargs``."""
    from anthropic import APIConnectionError, APIStatusError

    from app.analysis import budget

    max_tokens = token_budget(model, max_tokens)
    budget.check_call_estimate(
        model, system, budget.payload_text(user_content), max_tokens)
    kwargs = dict(
        model=model, max_tokens=max_tokens, system=system,
        messages=[{"role": "user",
                   "content": json.dumps(user_content, ensure_ascii=False)}],
    )
    kwargs.update(thinking_kwargs(model, effort))

    # Forensic copy of the outgoing request (no-op unless PROMPT_DUMP_DIR is set) — local
    # import, same as budget above, so a debug switch can't introduce an import cycle.
    from app.analysis import dump
    dump.dump_request(kind=kind, model=model, system=system,
                      user_content=user_content, max_tokens=max_tokens)

    try:
        msg = _send(_get_client(api_key), kwargs, on_text)
        stats = CallStats(kind=kind, model=model)
        stats.stop_reason = getattr(msg, "stop_reason", None)
        usage = getattr(msg, "usage", None)
        if usage:
            pin, pout = PRICES.get(model, (0, 0))
            stats.input_tokens = usage.input_tokens
            stats.output_tokens = usage.output_tokens
            stats.cost_usd = usage.input_tokens / 1e6 * pin + usage.output_tokens / 1e6 * pout
            logger.info(
                f"CLAUDE OK  {model} ({kind})  stop={stats.stop_reason}  "
                f"in={usage.input_tokens} out={usage.output_tokens} ~${stats.cost_usd:.4f}"
            )
        text = "".join(b.text for b in msg.content if b.type == "text")
        return text, stats
    except APIStatusError as e:
        raise _status_error(e)
    except APIConnectionError:
        raise AnalystError("🌐 Не вдалось з'єднатися з API. Перевір інтернет і спробуй ще.")


def _complete_vision(
    model: str, system: str, kind: str, files: list, api_key: Optional[str],
    max_tokens: int = 1200,
) -> Tuple[str, CallStats]:
    """One Claude completion over 1+ uploaded images/PDFs → (text, stats). Sibling of
    ``_complete`` for the checkup-upload OCR path (photos/PDFs instead of a JSON
    payload): the user turn carries one ``image``/``document`` content block per
    ``(media_type, data_b64)`` pair in ``files`` — several files in ONE request (up to
    CHECKUP_UPLOAD_BATCH_MAX) so Claude can tell whether they're pages of the same
    report or separate documents, instead of guessing that page-by-page. Everything
    else (thinking off, usage accounting, error mapping) mirrors ``_complete``."""
    from anthropic import APIConnectionError, APIStatusError

    from app.analysis import budget

    # An uploaded page costs roughly this many input tokens regardless of its base64 size,
    # so the estimate counts pages, not bytes (see budget.estimate_call_usd).
    max_tokens = token_budget(model, max_tokens)
    budget.check_call_estimate(
        model, system, "", max_tokens, extra_input_tokens=2000 * len(files))
    content = [
        {
            "type": "document" if media_type == "application/pdf" else "image",
            "source": {"type": "base64", "media_type": media_type, "data": data_b64},
        }
        for media_type, data_b64 in files
    ]
    kwargs = dict(
        model=model, max_tokens=max_tokens, system=system,
        messages=[{"role": "user", "content": content}],
    )
    kwargs.update(thinking_kwargs(model))

    # Forensic copy (no-op unless PROMPT_DUMP_DIR is set). The user turn here is raw
    # base64 image/PDF blocks — dump their shape, never the bytes, or one checkup upload
    # writes megabytes per call.
    from app.analysis import dump
    dump.dump_request(
        kind=kind, model=model, system=system, max_tokens=max_tokens,
        user_content={"files": [{"media_type": mt, "b64_len": len(b64)}
                                for mt, b64 in files]},
    )

    try:
        msg = _send(_get_client(api_key), kwargs)
        stats = CallStats(kind=kind, model=model)
        usage = getattr(msg, "usage", None)
        if usage:
            pin, pout = PRICES.get(model, (0, 0))
            stats.input_tokens = usage.input_tokens
            stats.output_tokens = usage.output_tokens
            stats.cost_usd = usage.input_tokens / 1e6 * pin + usage.output_tokens / 1e6 * pout
            logger.info(
                f"CLAUDE OK  {model} ({kind})  in={usage.input_tokens} "
                f"out={usage.output_tokens} ~${stats.cost_usd:.4f}"
            )
        text = "".join(b.text for b in msg.content if b.type == "text")
        return text, stats
    except APIStatusError as e:
        raise _status_error(e)
    except APIConnectionError:
        raise AnalystError("🌐 Не вдалось з'єднатися з API. Перевір інтернет і спробуй ще.")


def _complete_tools(
    model: str, system: str, messages: list, tools: list,
    api_key: Optional[str], max_tokens: int = 1200,
    on_text: Optional[Callable[[str], None]] = None,
) -> Tuple[object, "CallStats"]:
    """One tool-capable ``messages.create`` round → (msg, stats). Sibling of ``_complete``
    for a multi-turn tool-use loop (EP-09's ``/ask``): unlike ``_complete``, it takes the
    full running ``messages`` list (not a single user turn) and returns the **raw** Anthropic
    message — not just joined text — since the caller needs ``stop_reason`` and any
    ``tool_use`` content blocks to keep the loop going. Blocking; run on the dedicated Claude
    thread pool via ``_run_claude`` like every other Claude call.

    ``on_text`` (the web chat) streams the round instead: each text delta is handed to it
    as it arrives, on THIS worker thread — the callback must be thread-safe — and the
    final message is the SDK's accumulated one, so the caller sees exactly the same
    ``(msg, stats)`` either way. Same request, same price; only the wait is different.
    Tool inputs here are a few small fields, so they are left buffered (no eager input
    streaming): that keeps the server-side validation ``strict`` tools rely on."""
    from anthropic import APIConnectionError, APIStatusError

    from app.analysis import budget

    # The agent loop grows ``messages`` every round, so the estimate rises with it — an
    # /ask that keeps calling tools trips the per-call ceiling before it trips the monthly.
    max_tokens = token_budget(model, max_tokens)
    budget.check_call_estimate(
        model, system, budget.payload_text(messages) + budget.payload_text(tools),
        max_tokens)
    kwargs = dict(
        model=model, max_tokens=max_tokens, system=system,
        messages=messages, tools=tools,
    )
    kwargs.update(thinking_kwargs(model))

    # Forensic copy (no-op unless PROMPT_DUMP_DIR is set). /ask is a loop, so this writes
    # one file per ROUND: the growing `messages` list is what the model actually saw that
    # round. Tools go in by name — the schemas are static and identical every time.
    from app.analysis import dump
    dump.dump_request(
        # No `kind` parameter here — the loop's stats are hardcoded "ask" below, so match it.
        kind="ask", model=model, system=system, max_tokens=max_tokens,
        user_content={"messages": messages,
                      "tools": [t.get("name") for t in tools if isinstance(t, dict)]},
    )

    try:
        msg = _send(_get_client(api_key), kwargs, on_text)
        stats = CallStats(kind="ask", model=model)
        usage = getattr(msg, "usage", None)
        if usage:
            pin, pout = PRICES.get(model, (0, 0))
            stats.input_tokens = usage.input_tokens
            stats.output_tokens = usage.output_tokens
            stats.cost_usd = usage.input_tokens / 1e6 * pin + usage.output_tokens / 1e6 * pout
            logger.info(
                f"CLAUDE OK  {model} (ask-tool)  in={usage.input_tokens} "
                f"out={usage.output_tokens} ~${stats.cost_usd:.4f}"
            )
        return msg, stats
    except APIStatusError as e:
        raise _status_error(e)
    except APIConnectionError:
        raise AnalystError("🌐 Не вдалось з'єднатися з API. Перевір інтернет і спробуй ще.")

"""Self-service credential settings + admin user management.

``/settings`` lets a logged-in user store their own Garmin login, Anthropic key and
Telegram chat id (secrets are Fernet-encrypted via ``app.core.crypto`` on write and
never rendered back). ``/admin/users`` lets an admin create further accounts.
"""
import logging

from fastapi import APIRouter, Depends, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import current_user, login_session, logout_session, require_admin
from app.core.config import settings
from app.core.crypto import decrypt, encrypt, hash_password_async, verify_password_async
from app.core.impersonate import (
    IMPERSONATED_EMAIL_KEY,
    IMPERSONATOR_EMAIL_KEY,
    IMPERSONATOR_KEY,
)
from app.core.impersonate import clear as clear_impersonation
from app.core.tglink import deep_link
from app.db import oauth, users
from app.db.models import User
from app.dependencies import get_session
from app.garmin import mfa, personal_api, plan_sync, providers, repository
from app.garmin.credentials import load_credentials
from app.garmin.mfa import MFANotPending, MFARequired
from app.garmin.runtime import user_runtime
from app.templating import create_templates
from app.weather import geocode

logger = logging.getLogger("api")

templates = create_templates()

router = APIRouter(tags=["settings"])


def _safe_decrypt(token):
    if not token:
        return ""
    try:
        return decrypt(token)
    except Exception:
        return ""  # wrong/missing key — don't blow up the page


@router.get("/info", response_class=HTMLResponse)
async def info_page(request: Request, user: User = Depends(current_user)):
    return templates.TemplateResponse(
        request, "info.html",
        {
            "user": user,
            "bot_username": settings.TELEGRAM_BOT_USERNAME,
            # The MCP endpoint clients connect to, or None where the http transport
            # isn't deployed — the section is hidden then (see info.html).
            "mcp_url": (
                settings.MCP_PUBLIC_URL.rstrip("/") + "/mcp"
                if settings.MCP_PUBLIC_URL else None
            ),
        },
    )


@router.get("/settings", response_class=HTMLResponse)
async def settings_form(
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    return templates.TemplateResponse(
        request, "settings.html",
        {
            "user": user,
            # NF-08 http transport: which MCP clients currently hold a token for this
            # account. The consent screen promises the access can be taken back — this
            # is where that promise is kept.
            "mcp_clients": await oauth.active_clients_for_user(session, user.id),
            "mcp": request.query_params.get("mcp"),
            "garmin_email": _safe_decrypt(user.garmin_email_enc),
            "has_garmin_password": bool(user.garmin_password_enc),
            "has_anthropic": bool(user.anthropic_key_enc),
            "has_garth_token": bool(user.garth_token_enc),
            "has_personal_key": bool(user.garmin_personal_key_enc),
            "personal_api_enabled": settings.GARMIN_PERSONAL_API,
            "pkey": request.query_params.get("pkey"),
            "telegram_chat_id": user.telegram_chat_id or "",
            "weather_location": user.weather_location or "",
            # The thresholds the travel-aware location uses, so the field's hint states
            # the actual rule instead of a number that can drift out of sync with config.
            "weather_away_km": round(settings.WEATHER_AWAY_MIN_KM),
            "weather_away_days": settings.WEATHER_AWAY_MAX_AGE_DAYS,
            "garmin_sync_enabled": user.garmin_sync_enabled,
            "plan_adapt_enabled": user.plan_adapt_enabled,
            "alerts_enabled": user.alerts_enabled,
            "mood_tracking_enabled": user.mood_tracking_enabled,
            "timezone": user.timezone,
            "saved": request.query_params.get("saved") == "1",
            "geo": request.query_params.get("geo"),
            "pw": request.query_params.get("pw"),
            "tz": request.query_params.get("tz"),
            "garmin": request.query_params.get("garmin"),
            "garmin_mfa_pending": mfa.has_pending(user.id),
            "bot_username": settings.TELEGRAM_BOT_USERNAME,
            # None when APP_SECRET_KEY or the bot username is unset — the template then
            # falls back to the manual @userinfobot chat-id instructions.
            "telegram_link": deep_link(user.id),
        },
    )


@router.post("/settings/garmin-connect")
async def garmin_connect(
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """Try (re)connecting this user's Garmin session now, in this process — the only
    way to actually reach the MFA gate and park on it for /settings/garmin-mfa."""
    if user.is_demo:
        # This is the one place in the app that calls Garmin directly instead of
        # through user_runtime (see app.core.demo) — guard it explicitly so the demo
        # account can never be used as a live Garmin-login oracle.
        return RedirectResponse("/settings?garmin=demo", status_code=303)
    creds = load_credentials(user)
    if not (creds.garmin_email and creds.garmin_password):
        return RedirectResponse("/settings?garmin=nocreds", status_code=303)
    provider = providers.build_user_provider(creds)
    provider.interactive = True   # a person is here for the MFA code — bypass the hold-off
    try:
        await run_in_threadpool(provider.login)
    except MFARequired:
        return RedirectResponse("/settings?garmin=mfa", status_code=303)
    except Exception:
        logger.exception(f"GARMIN connect failed user={user.id}")
        return RedirectResponse("/settings?garmin=fail", status_code=303)
    if provider.new_token:
        user.garth_token_enc = encrypt(provider.new_token)
        await session.commit()
    return RedirectResponse("/settings?garmin=ok", status_code=303)


@router.post("/settings/garmin-mfa")
async def garmin_mfa_submit(
    code: str = Form(...),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    if user.is_demo:
        return RedirectResponse("/settings?garmin=demo", status_code=303)
    try:
        token = await run_in_threadpool(mfa.submit_code, user.id, code.strip())
    except MFANotPending:
        return RedirectResponse("/settings?garmin=expired", status_code=303)
    except Exception:
        logger.exception(f"GARMIN mfa submit failed user={user.id}")
        return RedirectResponse("/settings?garmin=badcode", status_code=303)
    user.garth_token_enc = encrypt(token)
    await session.commit()
    return RedirectResponse("/settings?garmin=ok", status_code=303)


@router.post("/settings")
async def settings_save(
    request: Request,
    garmin_email: str = Form(""),
    garmin_password: str = Form(""),
    anthropic_key: str = Form(""),
    garmin_personal_key: str = Form(""),
    garmin_personal_key_clear: str = Form(""),  # checkbox: "on" → forget the stored key
    telegram_chat_id: str = Form(""),
    weather_location: str = Form(""),
    garmin_sync: str = Form(""),   # checkbox: "on" when ticked, absent otherwise
    plan_adapt: str = Form(""),    # checkbox: "on" when ticked, absent otherwise
    alerts: str = Form(""),        # checkbox: "on" when ticked, absent otherwise (EP-08)
    mood_tracking: str = Form(""),  # checkbox: "on" when ticked, absent otherwise (NF-35)
    timezone: str = Form("Europe/Warsaw"),   # ST-14: IANA tz, validated below
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    # current_user and this route share the request session, so `user` is editable here.
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    tz_name = timezone.strip() or "Europe/Warsaw"
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return RedirectResponse("/settings?tz=fail", status_code=303)
    user.timezone = tz_name

    garmin_email = garmin_email.strip()
    if garmin_email:
        if garmin_email != _safe_decrypt(user.garmin_email_enc):
            user.garth_token_enc = None  # account changed → drop the saved session
        user.garmin_email_enc = encrypt(garmin_email)
    # Only a password that actually DIFFERS from the stored one drops the session. A
    # browser autofilling the field with the same value (Chrome ignores
    # autocomplete="off" on password inputs) used to wipe a working session on an
    # unrelated save — and the next tick then went for a fresh login + MFA.
    new_pw = garmin_password.strip()
    pw_changed = bool(new_pw) and new_pw != _safe_decrypt(user.garmin_password_enc)
    if pw_changed:
        user.garmin_password_enc = encrypt(new_pw)
        user.garth_token_enc = None  # new password → re-login next time
    if garmin_email or pw_changed:
        mfa.cancel(user.id)  # any pending MFA login was for the old creds
        if user.garmin_creds_invalid:
            # Fresh creds — clear the flag so the next fetch actually tries Garmin
            # again instead of short-circuiting on the old failure.
            user.garmin_creds_invalid = False
            await repository.set_state(
                session, user.id, repository.GARMIN_AUTH_INVALID_NOTIFIED_KEY, "")
    if anthropic_key.strip():
        user.anthropic_key_enc = encrypt(anthropic_key.strip())

    # Garmin Personal API key (app.garmin.personal_api). Checked once against Garmin's
    # token endpoint before it's stored: a key Garmin refuses is NOT saved (it would only
    # make every fetch take a detour). A check that can't reach a verdict (network, 5xx)
    # stores it anyway — the fetchers fall back to gconn on their own if it's bad.
    pkey_status = None
    pkey = garmin_personal_key.strip()
    if garmin_personal_key_clear and not pkey:
        user.garmin_personal_key_enc = None
        pkey_status = "cleared"
    elif pkey and not user.is_demo:
        verdict = await run_in_threadpool(personal_api.check_key, pkey)
        if verdict is False:
            pkey_status = "bad"
        else:
            user.garmin_personal_key_enc = encrypt(pkey)
            pkey_status = "ok" if verdict else "unchecked"

    tci = telegram_chat_id.strip()
    user.telegram_chat_id = int(tci) if tci.lstrip("-").isdigit() else None

    # Weather location: geocode once on change so the morning job has lat/lon directly.
    geo_failed = False
    loc = weather_location.strip()
    if not loc:
        user.weather_location = user.latitude = user.longitude = None
    elif loc != (user.weather_location or ""):
        hit = geocode(loc)
        if hit:
            user.latitude, user.longitude, user.weather_location = hit
        else:
            geo_failed = True  # keep the previous location, tell the user

    # Garmin calendar sync toggle. When it changes, apply it immediately (best-effort):
    # on → push the current window; off → clear everything we pushed.
    sync_on = bool(garmin_sync)
    sync_changed = sync_on != user.garmin_sync_enabled
    user.garmin_sync_enabled = sync_on

    # Adaptive-plan toggle (EP-02) — no side effect needed, the weekly/morning hooks
    # just check this flag on their next run.
    user.plan_adapt_enabled = bool(plan_adapt)

    # Health-alerts toggle (EP-08) — likewise no side effect; the morning health check
    # reads this flag on its next run. Off → the user gets no recovery-anomaly pushes.
    user.alerts_enabled = bool(alerts)

    # Daytime mood/energy check-in toggle (NF-35) — off by default; no side effect needed,
    # daytime_checkin_job just reads this flag on its next tick.
    user.mood_tracking_enabled = bool(mood_tracking)

    await session.commit()

    if sync_changed:
        try:
            async with user_runtime(session, user) as creds:
                if sync_on and creds.has_garmin:
                    await plan_sync.sync_plan_to_garmin(session, user.id)
                elif not sync_on:
                    await plan_sync.unpush_all(session, user.id)
        except Exception:
            logger.exception(f"Garmin sync toggle apply failed user={user.id}")

    q = "saved=1"
    if geo_failed:
        q += "&geo=fail"
    if pkey_status:
        q += f"&pkey={pkey_status}"
    return RedirectResponse(f"/settings?{q}", status_code=303)


@router.post("/settings/password")
async def change_password(
    current_password: str = Form(...),
    new_password: str = Form(...),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    if not await verify_password_async(current_password, user.password_hash):
        return RedirectResponse("/settings?pw=wrong", status_code=303)
    if len(new_password) < 6:
        return RedirectResponse("/settings?pw=short", status_code=303)
    user.password_hash = await hash_password_async(new_password)
    await session.commit()
    return RedirectResponse("/settings?pw=ok", status_code=303)


@router.post("/settings/mcp/revoke")
async def mcp_revoke(
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """Disconnect every MCP client holding a token for this account (NF-08).

    All-or-nothing on purpose: per-client revocation would need the UI to name clients
    the user never chose (they are dynamic registrations), and "cut it all off" is the
    action someone reaching for this button actually wants. Reconnecting is one consent
    screen away.
    """
    dropped = await oauth.revoke_user_grants(session, user.id)
    logger.warning(f"MCP OAuth: user {user.id} revoked all grants ({dropped} rows)")
    return RedirectResponse("/settings?mcp=revoked", status_code=303)


@router.get("/admin/users", response_class=HTMLResponse)
async def users_list(
    request: Request,
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    rows = (await session.execute(select(User).order_by(User.id))).scalars().all()
    denied = request.query_params.get("imp") == "denied"
    return templates.TemplateResponse(
        request, "users.html",
        {"users": rows, "current_user_id": admin.id, "user": admin,
         "error": "Цього користувача не можна переглядати (адмін або ти сам)."
                  if denied else None},
    )


@router.post("/admin/users")
async def users_create(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    is_admin: str = Form(""),
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    email = email.strip().lower()
    if await users.get_by_email(session, email):
        rows = (await session.execute(select(User).order_by(User.id))).scalars().all()
        return templates.TemplateResponse(
            request, "users.html",
            {"users": rows, "current_user_id": admin.id, "user": admin,
             "error": f"Користувач {email} вже існує."},
            status_code=409,
        )
    await users.create_user(
        session, email=email, password_hash=await hash_password_async(password),
        is_admin=bool(is_admin), is_approved=True,  # admin-created → active immediately
    )
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/approve")
async def users_approve(
    user_id: int,
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    u = await session.get(User, user_id)
    if u is not None:
        u.is_approved = True
        await session.commit()
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/active")
async def users_set_active(
    user_id: int,
    active: str = Form(...),  # "1" to activate, "0" to deactivate
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    u = await session.get(User, user_id)
    if u is not None and u.id != admin.id:  # never deactivate yourself
        u.is_active = active == "1"
        await session.commit()
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/impersonate")
async def users_impersonate(
    request: Request,
    user_id: int,
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    """Borrow this user's session, read-only (see ``app.core.impersonate``).

    ``user_id`` moves to the target so every route stays user-scoped untouched; the
    admin's own id is parked alongside it and is what ``/impersonate/stop`` reads back.
    Admins are not impersonable — that would hand admin rights to a session where "who
    did this" is already ambiguous, and there is nothing to support on such an account
    that ``/ui`` doesn't show."""
    target = await session.get(User, user_id)
    if target is None or target.id == admin.id or target.is_admin:
        return RedirectResponse("/admin/users?imp=denied", status_code=303)
    login_session(request, target)  # also clears any previous impersonation keys
    request.session[IMPERSONATOR_KEY] = admin.id
    request.session[IMPERSONATOR_EMAIL_KEY] = admin.email
    request.session[IMPERSONATED_EMAIL_KEY] = target.email
    # The audit trail for a borrowed session: it's read-only and spends nothing, but
    # somebody still looked at another person's data, and that belongs in the log.
    logger.warning(
        f"IMPERSONATE start admin={admin.id} ({admin.email}) → "
        f"user={target.id} ({target.email})"
    )
    return RedirectResponse("/dashboard", status_code=303)


@router.post("/impersonate/stop")
async def impersonate_stop(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Hand the session back to the admin who borrowed it.

    Deliberately depends on neither ``current_user`` (which refuses every write while
    impersonating — including this one) nor ``require_admin`` (the session's effective
    user is the non-admin target). It trusts only ``IMPERSONATOR_KEY``, and re-checks
    that it still points at a real admin before restoring anything: rights demoted
    mid-session must not be handed back."""
    admin_id = request.session.get(IMPERSONATOR_KEY)
    if admin_id is None:
        return RedirectResponse("/dashboard", status_code=303)
    impersonated = request.session.get(IMPERSONATED_EMAIL_KEY, "?")
    clear_impersonation(request.session)
    admin = await session.get(User, admin_id)
    if admin is None or not admin.is_admin or not admin.is_active:
        # The admin was deleted/demoted/deactivated while looking — there is no session
        # to go back to, so end it entirely rather than leave the borrowed one standing.
        logout_session(request)
        return RedirectResponse("/login", status_code=303)
    request.session["user_id"] = admin.id
    logger.warning(
        f"IMPERSONATE stop admin={admin.id} ({admin.email}) ← user={impersonated}"
    )
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/delete")
async def users_delete(
    user_id: int,
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    u = await session.get(User, user_id)
    if u is not None and u.id != admin.id:  # never delete yourself
        await session.delete(u)
        await session.commit()
    return RedirectResponse("/admin/users", status_code=303)

"""Garmin Connect **Personal API** — the official, read-only, per-athlete API (Oct 2026).

What it is: a user generates a key on Garmin Connect Web (valid 30/90/180/365 days, shown
once), and the key is exchanged for a 24-hour OAuth2 bearer token at
``POST {base}/personalapitoken-service/personal-api/personal-api-key/token`` with
``Authorization: ApiKey <key>``. There are no refresh tokens: a new access token is simply
minted from the key again. The data endpoints live on ``personal.connectapi.garmin.com``
and mostly mirror the unofficial connectapi paths we already call.

Why it exists here: every request it answers is one fewer through the unofficial
``python-garminconnect`` channel, which is the one that carries the ban risk. It is NOT a
replacement for that channel — the Personal API has no training readiness / status,
race predictions, endurance score, gear, calendar, workout writes, splits, exercise sets
or per-second series — so a user's gconn session stays in place for those, and every
fetcher that routes here falls back to gconn on any failure (see
``app.garmin.client._personal_or``).

Binding mirrors the provider: ``app.garmin.runtime.user_runtime`` binds a client when the
user has stored a key, and ``current()`` returns it (``None`` everywhere else — the legacy
``.env`` provider never gets one).
"""
import hashlib
import logging
import threading
import time as _time
from contextvars import ContextVar
from typing import Optional

import requests

from app.core.config import settings

logger = logging.getLogger("garmin")

TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
# FAQ: "Access tokens are valid for 24 hours or until the Personal API key expires". The
# token response's own shape is not documented, so when it carries no lifetime we assume
# a margin under the documented 24h rather than trusting it to the second.
DEFAULT_TOKEN_TTL_S = 23 * 3600
TOKEN_REFRESH_MARGIN_S = 10 * 60
REQUEST_TIMEOUT_S = 30


class PersonalApiKeyInvalid(Exception):
    """The token endpoint refused the key (401/403): expired, deleted, or mistyped. The
    client marks itself unusable for the rest of the runtime, so a dead key costs one
    request per run, not one per fetch; the fetchers fall back to gconn meanwhile."""


# Access tokens per key, shared across runtimes of one process. Keyed on a digest so the
# key itself never sits in a dict key / repr. One user's morning job, /report and the
# dashboard all reuse one token instead of minting a new one each.
_tokens: dict = {}
_tokens_lock = threading.Lock()


def _digest(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()


def _parse_token(resp: requests.Response) -> tuple:
    """``(access_token, ttl_seconds)`` from the token endpoint's answer.

    The response format is undocumented, so read it defensively: the usual OAuth2
    ``access_token``/``expires_in`` first, then camelCase spellings, then a body that is
    just the token. Raises ``ValueError`` when nothing usable came back."""
    data = None
    try:
        data = resp.json()
    except ValueError:
        pass
    token, ttl = None, None
    if isinstance(data, dict):
        token = data.get("access_token") or data.get("accessToken") or data.get("token")
        ttl = data.get("expires_in") or data.get("expiresIn")
    elif isinstance(data, str):
        token = data
    if not token:
        body = (resp.text or "").strip().strip('"')
        if body and " " not in body and not body.startswith(("{", "[")):
            token = body
    if not isinstance(token, str) or not token:
        raise ValueError("Personal API token response carried no access token")
    try:
        ttl = float(ttl)
    except (TypeError, ValueError):
        ttl = DEFAULT_TOKEN_TTL_S
    return token, max(60.0, min(ttl, DEFAULT_TOKEN_TTL_S + 3600))


class PersonalApiClient:
    """One user's Personal API access for the duration of a runtime."""

    def __init__(self, api_key: str, user_id: Optional[int] = None,
                 http: Optional[requests.Session] = None) -> None:
        self._key = api_key
        self._digest = _digest(api_key)
        self.user_id = user_id
        self.usable = True
        self._http = http or requests.Session()
        self._base = settings.GARMIN_PERSONAL_API_BASE.rstrip("/")

    def __repr__(self) -> str:  # never print the key
        return f"<PersonalApiClient user={self.user_id} usable={self.usable}>"

    # ---- token ----

    def _mint(self) -> str:
        r = self._http.post(
            self._base + TOKEN_PATH,
            # No ``Accept: application/json``: the token endpoint answers 406 to it (live,
            # Pi 2026-11-30) — it doesn't serve JSON there. Send what Garmin's own curl
            # example sends; _parse_token reads a JSON or a plain-text body either way.
            headers={"Authorization": f"ApiKey {self._key}", "Accept": "*/*"},
            timeout=REQUEST_TIMEOUT_S,
        )
        if r.status_code in (401, 403):
            self.usable = False
            raise PersonalApiKeyInvalid(f"token endpoint answered {r.status_code}")
        r.raise_for_status()
        token, ttl = _parse_token(r)
        with _tokens_lock:
            _tokens[self._digest] = (token, _time.time() + ttl - TOKEN_REFRESH_MARGIN_S)
        logger.info(f"GARMIN PERSONAL token minted for user {self.user_id}")
        return token

    def _token(self) -> str:
        with _tokens_lock:
            hit = _tokens.get(self._digest)
        if hit and hit[1] > _time.time():
            return hit[0]
        return self._mint()

    def _drop_token(self) -> None:
        with _tokens_lock:
            _tokens.pop(self._digest, None)

    # ---- requests ----

    def get(self, path: str, params: Optional[dict] = None):
        """GET a Personal API path → parsed JSON (``{}`` for an empty body).

        A 401 on a data call means the cached token died early (key rotated or deleted):
        drop it and retry exactly once with a fresh one — the token endpoint then decides
        whether the key itself is still good. Any other non-2xx raises ``HTTPError``,
        which carries ``.response`` so ``client._is_rate_limited`` sees a 429."""
        if not self.usable:
            raise PersonalApiKeyInvalid("key already refused in this runtime")
        for attempt in (0, 1):
            r = self._http.get(
                self._base + path,
                params=params,
                headers={"Authorization": f"Bearer {self._token()}",
                         "Accept": "application/json"},
                timeout=REQUEST_TIMEOUT_S,
            )
            if r.status_code == 401 and attempt == 0:
                self._drop_token()
                continue
            r.raise_for_status()
            if r.status_code == 204 or not (r.content or b"").strip():
                return {}
            return r.json()
        raise AssertionError("unreachable")  # pragma: no cover


_current: ContextVar = ContextVar("garmin_personal_api", default=None)


def build(api_key: Optional[str], user_id: Optional[int] = None) -> Optional[PersonalApiClient]:
    """A client for this key, or ``None`` when there is no key or the feature is off."""
    if not api_key or not settings.GARMIN_PERSONAL_API:
        return None
    return PersonalApiClient(api_key.strip(), user_id=user_id)


def set_current(client: Optional[PersonalApiClient]):
    return _current.set(client)


def reset_current(token) -> None:
    _current.reset(token)


def current() -> Optional[PersonalApiClient]:
    """The Personal API client bound for this context, if it is still usable."""
    c = _current.get()
    return c if c is not None and c.usable else None


def check_key(api_key: str) -> Optional[bool]:
    """Mint a token for ``api_key`` once — the /settings save check. ``True`` the key
    works, ``False`` Garmin refused it, ``None`` we couldn't tell (network, 5xx, an
    unreadable answer). Blocking: call it from a threadpool."""
    try:
        PersonalApiClient(api_key.strip())._mint()
        return True
    except PersonalApiKeyInvalid:
        return False
    except Exception as exc:
        logger.info(f"GARMIN PERSONAL key check inconclusive: {type(exc).__name__}: {exc}")
        return None


def clear_token_cache() -> None:
    """Forget every cached access token (tests; a key re-saved in /settings)."""
    with _tokens_lock:
        _tokens.clear()

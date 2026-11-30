"""Garmin Personal API (app.garmin.personal_api) + the client routing that prefers it.

Zero real network: the HTTP session is a fake, and the gconn provider is a recorder."""
import datetime as dt
import json

import anyio
import pytest

from app.garmin import client, personal_api, providers, service

D = dt.date(2026, 11, 29)


# ---------- fakes ----------

class _Resp:
    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        if text is None:
            text = "" if body is None else json.dumps(body)
        self.text = text
        self.content = text.encode()
        self._body = body

    def json(self):
        if self._body is None:
            return json.loads(self.text)
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code}", response=self)


class _Http:
    """Fake requests.Session: the token endpoint + a {path: body} route table."""

    def __init__(self, routes=None, token_status=200, token_body=None, data_status=None):
        self.routes = routes or {}
        self.token_status = token_status
        self.token_body = token_body if token_body is not None else {
            "access_token": "tok-1", "expires_in": 86400}
        self.data_status = data_status or {}
        self.posts = []
        self.gets = []

    def post(self, url, headers=None, timeout=None):
        self.posts.append((url, headers))
        return _Resp(self.token_status, self.token_body)

    def get(self, url, params=None, headers=None, timeout=None):
        path = url.split("garmin.com", 1)[1]
        self.gets.append((path, params, headers))
        status = self.data_status.get(path)
        if isinstance(status, list):
            status = status.pop(0) if status else None
        if status:
            return _Resp(status, {})
        if path not in self.routes:
            return _Resp(404, {})
        return _Resp(200, self.routes[path])


class _Gconn:
    """Recording stand-in for the gconn provider."""

    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls = []
        self.new_token = None

    def login(self):
        pass

    def connectapi(self, path, **kw):
        self.calls.append(path)
        return self.routes.get(path, {})

    @property
    def username(self):
        self.calls.append("profile")
        return "user"

    @property
    def display_name(self):
        self.calls.append("profile")
        return "disp"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    personal_api.clear_token_cache()
    client._personal_uds.clear()
    monkeypatch.setattr(client.settings, "GARMIN_RETRIES", 0)
    monkeypatch.setattr(client._limiter, "_interval", 0.0)
    yield
    personal_api.clear_token_cache()


@pytest.fixture
def bind():
    """Bind a fake gconn provider and (optionally) a Personal API client over ``http``."""
    tokens = []

    def _bind(http=None, gconn=None):
        g = gconn or _Gconn()
        tokens.append(("p", providers.set_current_provider(g)))
        pc = personal_api.PersonalApiClient("key-123", user_id=7, http=http) if http else None
        tokens.append(("a", personal_api.set_current(pc)))
        return g, pc

    yield _bind
    for kind, t in reversed(tokens):
        (providers.reset_current_provider if kind == "p" else personal_api.reset_current)(t)


# ---------- token handling ----------

@pytest.mark.parametrize("body,text,expect", [
    ({"access_token": "a", "expires_in": 3600}, None, ("a", 3600.0)),
    ({"accessToken": "b", "expiresIn": 7200}, None, ("b", 7200.0)),
    ({"token": "c"}, None, ("c", personal_api.DEFAULT_TOKEN_TTL_S)),
    (None, "rawtoken", ("rawtoken", personal_api.DEFAULT_TOKEN_TTL_S)),
])
def test_parse_token_shapes(body, text, expect):
    r = _Resp(200, body, text=text)
    if body is None:
        r.json = lambda: (_ for _ in ()).throw(ValueError("not json"))
    assert personal_api._parse_token(r) == expect


def test_parse_token_rejects_empty():
    with pytest.raises(ValueError):
        personal_api._parse_token(_Resp(200, {"foo": 1}))


def test_token_sent_as_apikey_and_reused():
    http = _Http(routes={"/hrv-service/hrv/x": {"ok": 1}})
    pc = personal_api.PersonalApiClient("key-123", http=http)
    assert pc.get("/hrv-service/hrv/x") == {"ok": 1}
    assert pc.get("/hrv-service/hrv/x") == {"ok": 1}
    assert len(http.posts) == 1                         # minted once, then cached
    url, headers = http.posts[0]
    assert url.endswith(personal_api.TOKEN_PATH)
    assert headers["Authorization"] == "ApiKey key-123"
    # The token endpoint answers 406 to "Accept: application/json" (live, 2026-11-30).
    assert "application/json" not in headers.get("Accept", "")
    assert http.gets[0][2]["Authorization"] == "Bearer tok-1"
    assert "key-123" not in repr(pc)


def test_data_401_remints_once():
    http = _Http(routes={"/p": {"v": 1}}, data_status={"/p": [401]})
    pc = personal_api.PersonalApiClient("k", http=http)
    assert pc.get("/p") == {"v": 1}
    assert len(http.posts) == 2


def test_refused_key_marks_client_unusable():
    http = _Http(token_status=401)
    pc = personal_api.PersonalApiClient("k", http=http)
    with pytest.raises(personal_api.PersonalApiKeyInvalid):
        pc.get("/p")
    assert pc.usable is False


def test_build_respects_master_switch(monkeypatch):
    assert personal_api.build(None) is None
    assert personal_api.build("k") is not None
    monkeypatch.setattr(personal_api.settings, "GARMIN_PERSONAL_API", False)
    assert personal_api.build("k") is None


def test_check_key_verdicts(monkeypatch):
    def mint_with(status):
        def _mint(self):
            if status == 401:
                self.usable = False
                raise personal_api.PersonalApiKeyInvalid("401")
            if status == 500:
                raise RuntimeError("boom")
            return "t"
        return _mint

    for status, verdict in ((200, True), (401, False), (500, None)):
        monkeypatch.setattr(personal_api.PersonalApiClient, "_mint", mint_with(status))
        assert personal_api.check_key("k") is verdict


# ---------- routing ----------

def test_without_key_everything_goes_to_gconn(bind):
    g, _ = bind()
    client.fetch_hrv(D)
    assert g.calls == [f"/hrv-service/hrv/{D}"]


def test_covered_fetch_uses_personal_and_skips_gconn(bind):
    http = _Http(routes={f"/hrv-service/hrv/{D}": {"hrvSummary": {"lastNightAvg": 51}}})
    g, _ = bind(http)
    assert client.fetch_hrv(D) == {"hrvSummary": {"lastNightAvg": 51}}
    assert g.calls == []


def test_personal_failure_falls_back_to_gconn(bind):
    path = f"/hrv-service/hrv/{D}"
    http = _Http(data_status={path: 503})
    g, _ = bind(http, _Gconn({path: {"hrvSummary": {"lastNightAvg": 40}}}))
    assert client.fetch_hrv(D) == {"hrvSummary": {"lastNightAvg": 40}}
    assert g.calls == [path]


def test_refused_key_falls_back_and_stops_trying(bind):
    http = _Http(token_status=403)
    g, pc = bind(http)
    client.fetch_hrv(D)
    client.fetch_body_battery(D)
    assert len(http.posts) == 1          # one refused mint, then the client is off
    assert pc.usable is False and personal_api.current() is None
    assert len(g.calls) == 2


def test_unexpected_shape_falls_back(bind):
    path = "/activitylist-service/activities/search/activities"
    http = _Http(routes={path: {"not": "a list"}})
    g, _ = bind(http, _Gconn({path: [{"activityId": 1}]}))
    assert client.fetch_activities(5) == [{"activityId": 1}]


def test_uncovered_fetch_still_uses_gconn(bind):
    http = _Http()
    g, _ = bind(http)
    client.fetch_training_readiness(D)
    assert http.gets == [] and g.calls == [f"/metrics-service/metrics/trainingreadiness/{D}"]


# ---------- adapters ----------

def test_sleep_wrapped_like_gconn_and_no_profile_lookup(bind):
    dto = {"deepSleepSeconds": 3600, "breathingDisruptionSeverity": "LOW",
           "sleepScores": {"overall": {"value": 80}}}
    http = _Http(routes={"/sleep-service/sleep/dailySleep": dto})
    g, _ = bind(http)
    r = client.fetch_sleep(D)
    assert r == {"dailySleepDTO": dto, "breathingDisruptionSeverity": "LOW"}
    assert http.gets[0][1] == {"date": D.isoformat()}
    assert g.calls == []                 # gconn's username lookup never happened


def test_stress_and_user_summary_share_one_request(bind):
    uds = {"averageStressLevel": 31, "maxStressLevel": 88, "totalSteps": 9000}
    http = _Http(routes={"/usersummary-service/usersummary/daily": uds})
    g, _ = bind(http)
    assert client.fetch_stress(D) == {"avgStressLevel": 31, "maxStressLevel": 88}
    assert client.fetch_user_summary(D) == uds
    assert len(http.gets) == 1 and http.gets[0][1] == {"calendarDate": D.isoformat()}
    assert g.calls == []


def test_weight_day_from_one_day_range(bind):
    entries = [{"weight": 72350, "date": 1}, {"weight": 72100, "date": 2}]
    avg = {"weight": 72225}
    http = _Http(routes={f"/weight-service/weight/range/{D}/{D}": {
        "dailyWeightSummaries": [{"summaryDate": str(D), "allWeightMetrics": entries}],
        "totalAverage": avg}})
    bind(http)
    assert client.fetch_weight(D) == {"dateWeightList": entries, "totalAverage": avg}
    assert service._daily_body(client.fetch_weight(D)) == {"weight_kg": 72.22}


def test_hr_zones_v2(bind, monkeypatch):
    monkeypatch.setattr(client, "_cache_get", lambda k: None)
    monkeypatch.setattr(client, "_cache_put", lambda *a: None)
    http = _Http(routes={"/biometric-service/heartRateZones/v2": [{
        "sport": "DEFAULT", "zone1Floor": 100, "zone2Floor": 120, "zone3Floor": 140,
        "zone4Floor": 155, "zone5Floor": 170, "maxHeartRateUsed": 188,
        "restingHrAutoUpdateUsed": True, "restingHeartRateUsed": 48}]})
    bind(http)
    z = client.fetch_hr_zones()
    assert z == {"z1": 100, "z2": 120, "z3": 140, "z4": 155, "z5": 170,
                 "max_hr": 188, "rest_hr": 48}


def test_daily_summary_backfills_rhr_and_overnight_hrv(bind, monkeypatch):
    """Personal-API sleep lacks gconn's top-level restingHeartRate / avgOvernightHrv; the
    service takes them from the user summary / HRV summary of the same day instead."""
    monkeypatch.setattr(client.settings, "BODY_METRICS", False)
    http = _Http(routes={
        "/sleep-service/sleep/dailySleep": {"deepSleepSeconds": 3600,
                                            "sleepScores": {"overall": {"value": 77}}},
        f"/hrv-service/hrv/{D}": {"hrvSummary": {"lastNightAvg": 52, "status": "BALANCED"}},
        "/usersummary-service/usersummary/daily": {"restingHeartRate": 47,
                                                   "averageStressLevel": 25},
    })
    bind(http)
    row = service.daily_summary(D)
    assert row["sleep_score"] == 77 and row["hrv_avg"] == 52 and row["stress_avg"] == 25
    assert row["extra"]["resting_hr"] == 47
    assert row["extra"]["overnight_hrv"] == 52


# ---------- runtime binding ----------

def test_user_runtime_binds_personal_client_only_with_key(monkeypatch):
    from types import SimpleNamespace

    from app.garmin import runtime
    from app.garmin.credentials import UserCredentials

    seen = []

    async def go(key):
        user = SimpleNamespace(id=5, is_demo=False, garmin_creds_invalid=False)
        monkeypatch.setattr(runtime, "load_credentials", lambda u: UserCredentials(
            user_id=5, garmin_personal_key=key))
        monkeypatch.setattr(providers, "build_user_provider", lambda c: _Gconn())
        async with runtime.user_runtime(None, user):
            seen.append(personal_api.current())
        seen.append(personal_api.current())

    anyio.run(go, None)
    anyio.run(go, "k-1")
    assert seen[0] is None and seen[1] is None
    assert isinstance(seen[2], personal_api.PersonalApiClient) and seen[2].user_id == 5
    assert seen[3] is None               # unbound again after the block


def test_recon_script_runs_against_a_fake_api(monkeypatch, capsys):
    """scripts.personal_api_recon is the live check for the adapters above; keep it runnable."""
    from scripts import personal_api_recon

    monkeypatch.setattr(client.settings, "BODY_METRICS", False)
    http = _Http(routes={
        "/sleep-service/sleep/dailySleep": {"sleepScores": {"overall": {"value": 70}}},
        f"/hrv-service/hrv/{D}": {"hrvSummary": {"lastNightAvg": 50}},
        "/usersummary-service/usersummary/daily": {"averageStressLevel": 20},
        "/wellness-service/wellness/bodyBattery/reports/daily": [{"charged": 40}],
        f"/metrics-service/metrics/maxmet/daily/{D}/{D}": [{"generic": {"vo2MaxValue": 50}}],
        f"/weight-service/weight/range/{D}/{D}": {},
        f"/weight-service/weight/range/{D - dt.timedelta(days=30)}/{D}": {},
        "/activitylist-service/activities/search/activities": [{"activityId": 9}],
        "/activity-service/activity/9": {"summaryDTO": {"duration": 60}},
        "/biometric-service/heartRateZones/v2": [{"zone1Floor": 100}],
    })
    real = personal_api.PersonalApiClient
    monkeypatch.setattr(personal_api, "PersonalApiClient",
                        lambda key, user_id=None: real(key, user_id=user_id, http=http))
    monkeypatch.setattr(client, "cache_del", lambda k: None)
    monkeypatch.setattr(client, "_cache_get", lambda k: None)
    monkeypatch.setattr(client, "_cache_put", lambda *a: None)
    assert personal_api_recon.run("k", D) == 0
    assert "FAIL" not in capsys.readouterr().out

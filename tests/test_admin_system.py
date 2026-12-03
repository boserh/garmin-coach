"""/admin/system: the Pi's temperature, throttling, load, collectd chart and services.

Every source the page touches (sysfs, vcgencmd, rrdtool, systemctl) is replaced, so the
test runs anywhere; Claude and Garmin are replaced with things that explode, because an
ops page has no business spending money or touching the athlete's account."""
import base64
import datetime as dt
import subprocess
from zoneinfo import ZoneInfo

import pytest

from app import pitemp, sysstatus
from tests.web_helpers import _seed_user

AT = dt.datetime(2026, 12, 3, 11, 40, 0, tzinfo=ZoneInfo("Europe/Warsaw"))
PNG = b"\x89PNG\r\n\x1a\nfake-chart"


@pytest.fixture
def no_llm_no_garmin(monkeypatch):
    import app.analysis.client as client_mod
    import app.garmin.providers as providers

    def boom(*a, **kw):
        raise AssertionError("/admin/system must not call out to Claude/Garmin")

    monkeypatch.setattr(client_mod, "_get_client", boom, raising=False)
    monkeypatch.setattr(providers, "get_provider", boom, raising=False)


@pytest.fixture
def sources(monkeypatch, no_llm_no_garmin):
    """Healthy defaults; a test overrides the one it is about via the returned dict."""
    state = {
        "snap": pitemp.Snapshot(at=AT, temp_c=34.6, throttle=pitemp.decode_throttled(0),
                                load=(0.12, 0.08, 0.05)),
        "chart": PNG,
        "units": {"garmin-web.service": {
            "LoadState": "loaded", "ActiveState": "active", "SubState": "running",
            "ActiveEnterTimestamp": "Thu 2026-12-03 11:19:26 CET", "NRestarts": "0",
            "MemoryCurrent": "88.0 MiB"}},
        "chart_calls": [],
    }

    monkeypatch.setattr(pitemp, "snapshot", lambda now=None, **kw: state["snap"])

    def render(hours, rrd_dir, run, tz=None, now=None):
        state["chart_calls"].append(hours)
        if isinstance(state["chart"], Exception):
            raise state["chart"]
        return state["chart"]

    monkeypatch.setattr(pitemp, "render_chart", render)

    def unit_status(name, run=None):
        if isinstance(state["units"], Exception):
            raise state["units"]
        return state["units"].get(name, {"LoadState": "not-found",
                                          "ActiveState": "inactive", "SubState": "dead"})

    monkeypatch.setattr(sysstatus, "unit_status", unit_status)
    return state


def test_page_shows_now_chart_and_services(auth_client, sources):
    r = auth_client.get("/admin/system")
    assert r.status_code == 200
    html = r.text
    assert "34.6 °C" in html
    assert "0.12 / 0.08 / 0.05" in html
    assert f'src="data:image/png;base64,{base64.b64encode(PNG).decode()}"' in html
    assert sources["chart_calls"] == [6]                 # default window
    assert "garmin-web" in html and "running" in html
    assert "2026-12-03 11:19:26" in html                 # weekday dropped
    assert "88.0 MiB" in html
    assert "collectd" in html and "не встановлено" in html
    assert 'href="/admin/system"' in html               # in the admin nav


def test_hours_switch_and_clamp(auth_client, sources):
    auth_client.get("/admin/system?hours=24")
    auth_client.get("/admin/system?hours=100000")
    auth_client.get("/admin/system?hours=0")
    assert sources["chart_calls"] == [24, pitemp.CHART_MAX_HOURS, 1]


def test_chart_problem_is_explained_not_broken(auth_client, sources):
    sources["chart"] = pitemp.ChartError("collectd уже створив файли, але ще не записав")
    r = auth_client.get("/admin/system")
    assert r.status_code == 200
    assert "ще не записав" in r.text
    assert "data:image/png" not in r.text


def test_failed_sources_degrade_per_line(auth_client, sources):
    sources["snap"] = pitemp.Snapshot(at=AT, temp_error="sysfs: nope", throttle_missing=True,
                                      load_error="no /proc")
    sources["units"] = FileNotFoundError("systemctl")
    r = auth_client.get("/admin/system")
    assert r.status_code == 200
    assert "sysfs: nope" in r.text
    assert "vcgencmd недоступний" in r.text
    assert "no /proc" in r.text
    assert "systemctl недоступний" in r.text


def test_hot_and_throttled_raise_banners(auth_client, sources):
    sources["snap"] = pitemp.Snapshot(at=AT, temp_c=81.2,
                                      throttle=pitemp.decode_throttled(0x50005),
                                      load=(3.0, 2.0, 1.0))
    html = auth_client.get("/admin/system").text
    assert "banner--danger" in html
    assert "на порозі тротлінгу" in html
    assert "Зараз: недонапруга, тротлінг" in html


def test_throttled_since_boot_only_is_a_warning(auth_client, sources):
    sources["snap"] = pitemp.Snapshot(at=AT, temp_c=40.0,
                                      throttle=pitemp.decode_throttled(0x50000),
                                      load=(0.1, 0.1, 0.1))
    html = auth_client.get("/admin/system").text
    assert "banner--warn" in html and "Від завантаження було" in html
    assert "banner--danger" not in html


def test_admin_only(client, sources):
    _seed_user(email="sys-user@example.com", password="pw", is_admin=False)
    client.post("/login", data={"email": "sys-user@example.com", "password": "pw"})
    r = client.get("/admin/system", follow_redirects=False)
    assert r.status_code == 403
    assert sources["chart_calls"] == []


# --- the module pieces the page leans on ----------------------------------------------

@pytest.mark.parametrize("temp,level", [
    (None, "unknown"), (45.0, "ok"), (pitemp.WARM_C, "warm"),
    (pitemp.THROTTLE_LINE_C - 0.1, "warm"), (pitemp.THROTTLE_LINE_C, "hot"),
])
def test_temp_level(temp, level):
    assert pitemp.temp_level(temp) == level


def test_snapshot_never_raises(tmp_path):
    def run(argv):
        raise FileNotFoundError(argv[0])

    snap = pitemp.snapshot(AT, sysfs_path=tmp_path / "x", loadavg_path=tmp_path / "y",
                           run=run)
    assert snap.temp_c is None and snap.temp_error
    assert snap.throttle is None and snap.throttle_missing
    assert snap.load is None and snap.load_error


def test_unit_status_parses_and_humanises():
    def run(argv):
        assert argv[:3] == ["systemctl", "show", "garmin-bot.service"]
        return subprocess.CompletedProcess(
            argv, 0, stdout="ActiveState=active\nMemoryCurrent=104857600\n", stderr="")

    props = sysstatus.unit_status("garmin-bot.service", run)
    assert props == {"ActiveState": "active", "MemoryCurrent": "100.0 MiB"}


def test_unit_status_reports_stderr_when_empty():
    def run(argv):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Failed to connect")

    assert sysstatus.unit_status("x.service", run) == {"error": "Failed to connect"}


# --- /proc fallbacks: memory without the memory cgroup, reload-in-place -----------------

def _fake_proc(root, procs, btime=1_796_000_000):
    """procs: {pid: (start_seconds_after_boot, rss_kb, [child pids])}."""
    import os

    hz = os.sysconf("SC_CLK_TCK")
    root.mkdir(exist_ok=True)
    (root / "stat").write_text(f"cpu 1 2 3\nbtime {btime}\n")
    for pid, (start_s, rss_kb, kids) in procs.items():
        d = root / str(pid)
        (d / "task" / str(pid)).mkdir(parents=True)
        (d / "task" / str(pid) / "children").write_text(" ".join(map(str, kids)))
        fields = ["0"] * 18 + [str(int(start_s * hz)), "0", "0"]
        (d / "stat").write_text(f"{pid} (gunicorn: m) aster) S " + " ".join(fields) + "\n")
        (d / "status").write_text(f"Name:\tgunicorn\nVmRSS:\t{rss_kb} kB\n")
    return root


def _show(text):
    def run(argv):
        return subprocess.CompletedProcess(argv, 0, stdout=text, stderr="")

    return run


def test_memory_falls_back_to_rss_of_the_tree(tmp_path):
    proc = _fake_proc(tmp_path / "proc", {100: (10, 30_720, [101]), 101: (11, 51_200, [])})
    props = sysstatus.unit_status(
        "garmin-web.service", _show("MainPID=100\nMemoryCurrent=[not set]\n"), proc)
    assert props["MemoryCurrent"] == "80.0 MiB (RSS)"      # 30 + 50 MiB, children counted
    assert "ReloadedAt" not in props                       # worker started with the master


def test_cgroup_memory_wins_when_systemd_has_it(tmp_path):
    proc = _fake_proc(tmp_path / "proc", {100: (10, 30_720, [])})
    props = sysstatus.unit_status(
        "garmin-bot.service", _show("MainPID=100\nMemoryCurrent=104857600\n"), proc)
    assert props["MemoryCurrent"] == "100.0 MiB"


def test_reload_in_place_is_detected(tmp_path):
    # master up since boot+10 s, its worker respawned by a SIGHUP 9 days later
    proc = _fake_proc(tmp_path / "proc",
                      {100: (10, 30_720, [102]), 102: (9 * 86_400, 51_200, [])})
    props = sysstatus.unit_status(
        "garmin-web.service", _show("MainPID=100\nMemoryCurrent=[not set]\n"), proc)
    expect = dt.datetime.fromtimestamp(1_796_000_000 + 9 * 86_400)
    assert props["ReloadedAt"] == expect.strftime("%Y-%m-%d %H:%M:%S")


def test_no_main_pid_reads_no_proc(tmp_path):
    props = sysstatus.unit_status(
        "garmin-backup.service", _show("MainPID=0\nMemoryCurrent=[not set]\n"),
        tmp_path / "nope")
    assert props["MemoryCurrent"] == "[not set]"
    assert "ReloadedAt" not in props


def test_page_shows_reload_and_timer_states(auth_client, sources):
    sources["units"] = {
        "garmin-web.service": {
            "LoadState": "loaded", "ActiveState": "active", "SubState": "running",
            "ActiveEnterTimestamp": "Tue 2026-11-24 16:45:29 CET", "NRestarts": "0",
            "MemoryCurrent": "118.4 MiB (RSS)", "ReloadedAt": "2026-12-03 11:50:58"},
        "garmin-backup.service": {
            "LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead",
            "Result": "success", "ExecMainStartTimestamp": "Thu 2026-12-03 03:15:01 CET"},
    }
    html = auth_client.get("/admin/system").text
    assert "2026-11-24 16:45:29" in html and "reload 2026-12-03 11:50:58" in html
    assert "118.4 MiB (RSS)" in html
    assert "чекає таймер" in html and "запуск 2026-12-03 03:15:01" in html

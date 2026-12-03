"""Raspberry Pi /temp, /temp_on, /temp_off (admin bot): the pure reader in app.pitemp
with a fake sysfs file + fake vcgencmd, and the bot.pitemp handlers / restore against
an in-memory DB and a fake JobQueue. No real hardware, no Telegram, no network."""
import datetime as dt
import subprocess
from contextlib import asynccontextmanager
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import bot.pitemp as bot_pitemp
from app import pitemp
from app.core.config import settings
from app.db.models import BotState, User
from app.garmin import repository

NOW = dt.datetime(2026, 12, 3, 14, 5, 12, tzinfo=ZoneInfo("Europe/Warsaw"))


def _runner(outputs):
    """Fake vcgencmd: maps the subcommand to stdout, or to an exception to raise."""
    calls = []

    def run(argv):
        calls.append(list(argv))
        out = outputs[argv[1]]
        if isinstance(out, BaseException):
            raise out
        return out

    run.calls = calls
    return run


@pytest.fixture
def sysfs(tmp_path):
    temp = tmp_path / "temp"
    temp.write_text("48312\n")
    load = tmp_path / "loadavg"
    load.write_text("0.15 0.20 0.18 1/234 5678\n")
    return SimpleNamespace(temp=temp, load=load, missing=tmp_path / "nope")


# --- temperature parsing --------------------------------------------------------------

def test_parse_sysfs_millidegrees():
    assert pitemp.parse_sysfs_temp("48312\n") == pytest.approx(48.312)
    assert pitemp.parse_sysfs_temp("-1500") == pytest.approx(-1.5)


def test_parse_vcgencmd_temp():
    assert pitemp.parse_vcgencmd_temp("temp=51.6'C\n") == pytest.approx(51.6)
    with pytest.raises(ValueError):
        pitemp.parse_vcgencmd_temp("error")


def test_read_cpu_temp_prefers_sysfs(sysfs):
    run = _runner({"measure_temp": "temp=99.9'C"})
    assert pitemp.read_cpu_temp(sysfs.temp, run) == pytest.approx(48.312)
    assert run.calls == []  # vcgencmd never touched while sysfs works


def test_read_cpu_temp_falls_back_to_vcgencmd(sysfs):
    run = _runner({"measure_temp": "temp=51.6'C\n"})
    assert pitemp.read_cpu_temp(sysfs.missing, run) == pytest.approx(51.6)
    assert run.calls == [["vcgencmd", "measure_temp"]]


def test_read_cpu_temp_both_fail(sysfs):
    run = _runner({"measure_temp": FileNotFoundError("vcgencmd")})
    with pytest.raises(pitemp.TempReadError):
        pitemp.read_cpu_temp(sysfs.missing, run)


# --- get_throttled --------------------------------------------------------------------

def test_parse_throttled():
    assert pitemp.parse_throttled("throttled=0x50005\n") == 0x50005
    assert pitemp.parse_throttled("throttled=0x0") == 0


def test_decode_throttled_zero_is_ok():
    st = pitemp.decode_throttled(0x0)
    assert st.ok and st.current == [] and st.since_boot == []
    assert st.describe() == "OK"


def test_decode_throttled_0x50000_since_boot_only():
    st = pitemp.decode_throttled(0x50000)
    assert not st.ok
    assert st.current == []
    assert st.since_boot == ["недонапруга", "тротлінг"]
    assert st.describe() == "зараз: OK; від завантаження: недонапруга, тротлінг (0x50000)"


def test_decode_throttled_0x50005_current_and_since_boot():
    st = pitemp.decode_throttled(0x50005)
    assert st.current == ["недонапруга", "тротлінг"]
    assert st.since_boot == ["недонапруга", "тротлінг"]


def test_decode_throttled_every_flag():
    st = pitemp.decode_throttled(0xF000F)
    assert len(st.current) == len(st.since_boot) == 4


def test_read_throttled_without_vcgencmd_is_none():
    assert pitemp.read_throttled(_runner({"get_throttled": FileNotFoundError()})) is None


# --- the message ----------------------------------------------------------------------

def test_build_report_happy_path(sysfs):
    run = _runner({"get_throttled": "throttled=0x0\n"})
    text = pitemp.build_report(NOW, sysfs_path=sysfs.temp, loadavg_path=sysfs.load, run=run)
    assert "48.3 °C" in text                       # one decimal place
    assert "Тротлінг: OK" in text
    assert "0.15 / 0.20 / 0.18" in text
    assert "2026-12-03 14:05:12 CET" in text


def test_build_report_throttled_and_no_vcgencmd(sysfs):
    run = _runner({"get_throttled": "throttled=0x50005"})
    text = pitemp.build_report(NOW, sysfs_path=sysfs.temp, loadavg_path=sysfs.load, run=run)
    assert "⚠️ Тротлінг: зараз: недонапруга, тротлінг" in text

    run = _runner({"get_throttled": FileNotFoundError()})
    text = pitemp.build_report(NOW, sysfs_path=sysfs.temp, loadavg_path=sysfs.load, run=run)
    assert "н/д" in text


def test_build_report_never_raises(sysfs):
    run = _runner({
        "measure_temp": FileNotFoundError("vcgencmd"),
        "get_throttled": subprocess.CalledProcessError(255, "vcgencmd"),
    })
    text = pitemp.build_report(
        NOW, sysfs_path=sysfs.missing, loadavg_path=sysfs.missing, run=run)
    assert "Не вдалося прочитати температуру" in text
    assert "get_throttled" in text
    assert "loadavg" in text
    assert "2026-12-03" in text  # the timestamp still goes out


# --- bot handlers ---------------------------------------------------------------------

class _FakeJob:
    def __init__(self, callback, name, chat_id, interval, first):
        self.callback, self.name, self.chat_id = callback, name, chat_id
        self.interval, self.first = interval, first
        self.removed = False

    def schedule_removal(self):
        self.removed = True


class _FakeJobQueue:
    def __init__(self):
        self.all = []

    def run_repeating(self, callback, interval, first=None, name=None, chat_id=None, **_):
        job = _FakeJob(callback, name, chat_id, interval, first)
        self.all.append(job)
        return job

    def get_jobs_by_name(self, name):
        return [j for j in self.all if j.name == name and not j.removed]

    def live(self):
        return [j for j in self.all if not j.removed]


class _Msg:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text):
        self.replies.append(text)


def _update(chat_id):
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id), effective_message=_Msg())


@pytest.fixture
def db(session, monkeypatch):
    @asynccontextmanager
    async def maker():
        yield session

    monkeypatch.setattr(bot_pitemp, "async_session_maker", maker)
    return session


async def _owner(session, chat_id=111):
    u = User(email="o@e.com", password_hash="h", is_approved=True, is_active=True,
             is_admin=True, telegram_chat_id=chat_id)
    session.add(u)
    await session.commit()
    await session.refresh(u)
    return u


async def test_temp_replies_with_report(monkeypatch):
    monkeypatch.setattr(pitemp, "build_report", lambda now=None, **_: "🌡 CPU: 48.3 °C")
    upd = _update(111)
    await bot_pitemp.temp(upd, SimpleNamespace())
    assert upd.effective_message.replies == ["🌡 CPU: 48.3 °C"]


async def test_temp_on_twice_schedules_once(db, monkeypatch):
    monkeypatch.setattr(settings, "PI_TEMP_INTERVAL_MIN", 30)
    owner = await _owner(db)
    jq = _FakeJobQueue()
    ctx = SimpleNamespace(job_queue=jq)

    first, second = _update(111), _update(111)
    await bot_pitemp.temp_on(first, ctx)
    await bot_pitemp.temp_on(second, ctx)

    assert len(jq.live()) == 1
    job = jq.live()[0]
    assert job.chat_id == 111 and job.interval == 30 * 60
    assert "увімкнено" in first.effective_message.replies[-1]
    assert "вже" in second.effective_message.replies[-1]
    assert await repository.get_state(db, owner.id, "pitemp:111") == "on"


async def test_interval_is_configurable(db, monkeypatch):
    monkeypatch.setattr(settings, "PI_TEMP_INTERVAL_MIN", 5)
    await _owner(db)
    jq = _FakeJobQueue()
    await bot_pitemp.temp_on(_update(111), SimpleNamespace(job_queue=jq))
    assert jq.live()[0].interval == 5 * 60


async def test_temp_off_when_not_enabled(db):
    owner = await _owner(db)
    upd = _update(111)
    await bot_pitemp.temp_off(upd, SimpleNamespace(job_queue=_FakeJobQueue()))
    assert "не були" in upd.effective_message.replies[-1]
    assert await repository.get_state(db, owner.id, "pitemp:111") != "on"


async def test_temp_off_after_on(db):
    owner = await _owner(db)
    jq = _FakeJobQueue()
    ctx = SimpleNamespace(job_queue=jq)
    await bot_pitemp.temp_on(_update(111), ctx)

    upd = _update(111)
    await bot_pitemp.temp_off(upd, ctx)
    assert jq.live() == []
    assert "вимкнено" in upd.effective_message.replies[-1]
    assert await repository.get_state(db, owner.id, "pitemp:111") == "off"


async def test_temp_on_unlinked_chat_schedules_nothing(db):
    jq = _FakeJobQueue()
    upd = _update(999)
    await bot_pitemp.temp_on(upd, SimpleNamespace(job_queue=jq))
    assert jq.live() == []
    assert "не прив'язаний" in upd.effective_message.replies[-1]


async def test_restore_on_startup(db, monkeypatch):
    monkeypatch.setattr(settings, "PI_TEMP_INTERVAL_MIN", 30)
    owner = await _owner(db)
    db.add_all([
        BotState(user_id=owner.id, key="pitemp:111", value="on"),
        BotState(user_id=owner.id, key="pitemp:222", value="off"),
        BotState(user_id=owner.id, key="pitemp:junk", value="on"),
        BotState(user_id=owner.id, key="other", value="on"),
    ])
    await db.commit()

    jq = _FakeJobQueue()
    assert await bot_pitemp.restore_temp_jobs(jq) == 1
    assert [(j.name, j.chat_id) for j in jq.live()] == [("pitemp:111", 111)]
    # a second restore (or a /temp_on afterwards) never duplicates the job
    assert await bot_pitemp.restore_temp_jobs(jq) == 0
    await bot_pitemp.temp_on(_update(111), SimpleNamespace(job_queue=jq))
    assert len(jq.live()) == 1


async def test_job_survives_send_failure(monkeypatch):
    monkeypatch.setattr(pitemp, "build_report", lambda now=None, **_: "report")
    sent = []

    async def send_message(chat_id, text):
        sent.append((chat_id, text))
        raise RuntimeError("telegram down")

    ctx = SimpleNamespace(job=SimpleNamespace(chat_id=111),
                          bot=SimpleNamespace(send_message=send_message))
    await bot_pitemp.temp_job(ctx)  # must not raise
    assert sent == [(111, "report")]


# --- /temp_chart: rrdtool over collectd's RRDs ----------------------------------------

PNG = b"\x89PNG\r\n\x1a\nfake"
NOW_TS = 1_796_300_000
LASTUPDATE_OK = f" value\n\n{NOW_TS - 60}: 48.3\n".encode()


def _rrd(graph=PNG, lastupdate=LASTUPDATE_OK, seen=None):
    """Fake rrdtool: ``lastupdate`` and ``graph`` answers (bytes, or an exception)."""
    def run(argv):
        if seen is not None:
            seen.append(list(argv))
        out = lastupdate if argv[1] == "lastupdate" else graph
        if isinstance(out, BaseException):
            raise out
        return out

    return run


@pytest.fixture
def rrd_dir(tmp_path):
    d = tmp_path / "localhost"
    (d / "thermal-thermal_zone0").mkdir(parents=True)
    (d / "load").mkdir()
    (d / pitemp.TEMP_RRD).write_bytes(b"")
    (d / pitemp.LOAD_RRD).write_bytes(b"")
    return d


def test_chart_argv_reads_collectd_layout():
    argv = pitemp.chart_argv(6, pitemp.RRD_DIR)
    assert argv[:3] == ["rrdtool", "graph", "-"]
    assert argv[argv.index("--start") + 1] == "-6h"
    defs = [a for a in argv if a.startswith("DEF:")]
    assert ("DEF:t=/var/lib/collectd/rrd/localhost/thermal-thermal_zone0/"
            "temperature.rrd:value:AVERAGE") in defs
    assert ("DEF:l=/var/lib/collectd/rrd/localhost/load/load.rrd:shortterm:AVERAGE"
            in defs)


def test_chart_argv_escapes_colons_in_paths():
    argv = pitemp.chart_argv(6, "/odd:dir")
    assert any(a.startswith("DEF:t=/odd\\:dir/") for a in argv)


def test_render_chart_returns_png_and_clamps_hours(rrd_dir):
    seen = []
    run = _rrd(seen=seen)
    assert pitemp.render_chart(6, rrd_dir, run, now=NOW_TS) == PNG
    assert seen[0][:2] == ["rrdtool", "lastupdate"]
    pitemp.render_chart(10_000, rrd_dir, run, now=NOW_TS)
    assert seen[-1][seen[-1].index("--start") + 1] == f"-{pitemp.CHART_MAX_HOURS}h"


def test_render_chart_without_collectd_data(tmp_path):
    with pytest.raises(pitemp.ChartError, match="collectd"):
        pitemp.render_chart(6, tmp_path, lambda argv: PNG)


def test_render_chart_without_rrdtool(rrd_dir):
    run = _rrd(lastupdate=FileNotFoundError("rrdtool"))
    with pytest.raises(pitemp.ChartError, match="rrdtool не встановлено"):
        pitemp.render_chart(6, rrd_dir, run, now=NOW_TS)


def test_render_chart_rrdtool_error_carries_stderr(rrd_dir):
    err = subprocess.CalledProcessError(1, "rrdtool", stderr=b"ERROR: opening x.rrd")
    with pytest.raises(pitemp.ChartError, match="opening x.rrd"):
        pitemp.render_chart(6, rrd_dir, _rrd(graph=err), now=NOW_TS)


def test_render_chart_rejects_non_png(rrd_dir):
    with pytest.raises(pitemp.ChartError):
        pitemp.render_chart(6, rrd_dir, _rrd(graph=b"not a png"), now=NOW_TS)


def test_parse_lastupdate():
    assert pitemp.parse_lastupdate(" value\n\n1796293302: 50\n") == 1796293302
    assert pitemp.parse_lastupdate(
        " shortterm midterm longterm\n\n1796293302: 0.3 0.2 0.1\n") == 1796293302
    # created, never written: creation time with every value U → no sample
    assert pitemp.parse_lastupdate(" value\n\n1796293291: U\n") is None
    with pytest.raises(ValueError):
        pitemp.parse_lastupdate("garbage")


def test_render_chart_explains_freshly_created_files(rrd_dir):
    """The screenshot case: collectd just started, files exist, nothing flushed yet →
    a sentence about the write cache instead of an all-nan chart."""
    seen = []
    run = _rrd(lastupdate=b" value\n\n1796293291: U\n", seen=seen)
    with pytest.raises(pitemp.ChartError, match="ще не записав жодного значення"):
        pitemp.render_chart(1, rrd_dir, run, now=NOW_TS)
    assert all(a[1] != "graph" for a in seen)


def test_render_chart_explains_stale_data(rrd_dir):
    stale = f" value\n\n{NOW_TS - 3 * 3600}: 48.3\n".encode()
    with pytest.raises(pitemp.ChartError, match="востаннє записав 2026-"):
        pitemp.render_chart(1, rrd_dir, _rrd(lastupdate=stale), tz="Europe/Warsaw",
                            now=NOW_TS)
    # …but a 6 h window still covers it, so that one draws
    assert pitemp.render_chart(6, rrd_dir, _rrd(lastupdate=stale), now=NOW_TS) == PNG


def test_render_chart_with_real_rrdtool(tmp_path):
    """End to end through the real binary, RRDs shaped like collectd writes them."""
    import shutil
    import time

    if shutil.which("rrdtool") is None:
        pytest.skip("rrdtool not installed")
    d = tmp_path / "localhost"
    (d / "thermal-thermal_zone0").mkdir(parents=True)
    (d / "load").mkdir()
    now = int(time.time())
    start = now - 3 * 3600
    temp, load = str(d / pitemp.TEMP_RRD), str(d / pitemp.LOAD_RRD)
    rra = ["RRA:AVERAGE:0.1:1:1200", "RRA:MAX:0.1:1:1200"]
    subprocess.run(["rrdtool", "create", temp, "--start", str(start - 30), "--step", "30",
                    "DS:value:GAUGE:60:U:U", *rra], check=True)
    subprocess.run(["rrdtool", "create", load, "--start", str(start - 30), "--step", "30",
                    "DS:shortterm:GAUGE:60:0:5000", "DS:midterm:GAUGE:60:0:5000",
                    "DS:longterm:GAUGE:60:0:5000", *rra], check=True)
    ts = range(start, now, 30)
    subprocess.run(["rrdtool", "update", temp, *(f"{t}:48.5" for t in ts)], check=True)
    subprocess.run(["rrdtool", "update", load, *(f"{t}:0.3:0.2:0.1" for t in ts)],
                   check=True)

    png = pitemp.render_chart(2, d)
    assert png.startswith(b"\x89PNG")


class _PhotoMsg(_Msg):
    def __init__(self):
        super().__init__()
        self.photos = []

    async def reply_photo(self, photo, caption=None):
        self.photos.append((photo, caption))


def _chart_update():
    return SimpleNamespace(effective_chat=SimpleNamespace(id=111),
                           effective_message=_PhotoMsg())


async def test_temp_chart_defaults_to_six_hours(monkeypatch):
    calls = []

    def fake_render(hours, rrd_dir, run, tz=None):
        calls.append((hours, rrd_dir))
        return PNG

    monkeypatch.setattr(pitemp, "render_chart", fake_render)
    monkeypatch.setattr(settings, "PI_TEMP_RRD_DIR", "/rrd/localhost")
    upd = _chart_update()
    await bot_pitemp.temp_chart(upd, SimpleNamespace(args=[]))
    assert calls == [(6, pitemp.Path("/rrd/localhost"))]
    assert upd.effective_message.photos == [(PNG, "🌡 Температура Pi за останні 6 год")]


async def test_temp_chart_takes_hours_argument(monkeypatch):
    seen = []
    monkeypatch.setattr(pitemp, "render_chart",
                        lambda hours, rrd_dir, run, tz=None: seen.append(hours) or PNG)
    await bot_pitemp.temp_chart(_chart_update(), SimpleNamespace(args=["12"]))
    assert seen == [12]


@pytest.mark.parametrize("arg", ["abc", "0", "1000"])
async def test_temp_chart_rejects_bad_hours(monkeypatch, arg):
    monkeypatch.setattr(pitemp, "render_chart", lambda *a, **kw: pytest.fail("rendered"))
    upd = _chart_update()
    await bot_pitemp.temp_chart(upd, SimpleNamespace(args=[arg]))
    assert "Використання" in upd.effective_message.replies[-1]
    assert upd.effective_message.photos == []


async def test_temp_chart_explains_missing_history(monkeypatch):
    def boom(*a, **kw):
        raise pitemp.ChartError("Немає історії: collectd")

    monkeypatch.setattr(pitemp, "render_chart", boom)
    upd = _chart_update()
    await bot_pitemp.temp_chart(upd, SimpleNamespace(args=[]))
    assert upd.effective_message.replies == ["📉 Немає історії: collectd"]

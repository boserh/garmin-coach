"""Raspberry Pi thermal/throttling readout for the admin bot's ``/temp`` commands.

Pure-ish and dependency-free: every reader takes its source (a sysfs path, a command
runner) as an argument, so tests feed a fake file / fake ``vcgencmd`` output and never
touch the real hardware. Nothing here talks to Telegram, the DB, Garmin or Claude.

Sources, in order of preference:

* CPU temperature — ``/sys/class/thermal/thermal_zone0/temp`` (millidegrees C); only if
  that file is unreadable, ``vcgencmd measure_temp`` (``temp=48.3'C``).
* Throttling — ``vcgencmd get_throttled`` (``throttled=0x50005``), optional: a box
  without ``vcgencmd`` (a dev machine, a non-Pi) reports "н/д" rather than failing.
* Load average — ``/proc/loadavg``.

``build_report`` never raises: each section degrades to its own error line, so one bad
source can't take the whole message (or the periodic job) down with it.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Sequence
from zoneinfo import ZoneInfo

SYSFS_TEMP = Path("/sys/class/thermal/thermal_zone0/temp")
LOADAVG = Path("/proc/loadavg")
VCGENCMD_TIMEOUT_S = 5

# get_throttled bit layout (Raspberry Pi firmware): bits 0-3 are the CURRENT state,
# bits 16-19 the same four conditions "has occurred since boot".
THROTTLE_FLAGS = (
    (0, "недонапруга"),                 # under-voltage detected
    (1, "частоту обмежено"),            # arm frequency capped
    (2, "тротлінг"),                    # currently throttled
    (3, "м'який ліміт температури"),    # soft temperature limit active
)
SINCE_BOOT_SHIFT = 16

# A command runner: argv → stdout. Raises FileNotFoundError when the binary is absent,
# OSError/subprocess errors on failure.
Runner = Callable[[Sequence[str]], str]


class TempReadError(RuntimeError):
    """Neither sysfs nor vcgencmd produced a usable temperature."""


def run_command(argv: Sequence[str]) -> str:
    """Default runner: run ``argv`` with a short timeout and return stdout."""
    if shutil.which(argv[0]) is None:
        raise FileNotFoundError(argv[0])
    proc = subprocess.run(
        list(argv), capture_output=True, text=True, timeout=VCGENCMD_TIMEOUT_S, check=True,
    )
    return proc.stdout


# --- parsing -------------------------------------------------------------------------

def parse_sysfs_temp(raw: str) -> float:
    """``"48312\\n"`` (millidegrees) → ``48.312`` °C."""
    return int(raw.strip()) / 1000.0


_VC_TEMP_RE = re.compile(r"temp=\s*(-?\d+(?:\.\d+)?)")


def parse_vcgencmd_temp(out: str) -> float:
    """``"temp=48.3'C"`` → ``48.3``."""
    m = _VC_TEMP_RE.search(out)
    if m is None:
        raise ValueError(f"unexpected vcgencmd measure_temp output: {out!r}")
    return float(m.group(1))


_VC_THROTTLED_RE = re.compile(r"throttled=\s*(0x[0-9a-fA-F]+|\d+)")


def parse_throttled(out: str) -> int:
    """``"throttled=0x50005"`` → ``0x50005``."""
    m = _VC_THROTTLED_RE.search(out)
    if m is None:
        raise ValueError(f"unexpected vcgencmd get_throttled output: {out!r}")
    return int(m.group(1), 0)


@dataclass(frozen=True)
class ThrottleStatus:
    value: int
    current: List[str] = field(default_factory=list)
    since_boot: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.value == 0

    def describe(self) -> str:
        if self.ok:
            return "OK"
        now = ", ".join(self.current) or "OK"
        boot = ", ".join(self.since_boot) or "—"
        return f"зараз: {now}; від завантаження: {boot} ({self.value:#x})"


def decode_throttled(value: int) -> ThrottleStatus:
    """Split a ``get_throttled`` bitmask into current / since-boot condition names."""
    current = [name for bit, name in THROTTLE_FLAGS if value & (1 << bit)]
    since = [name for bit, name in THROTTLE_FLAGS if value & (1 << (bit + SINCE_BOOT_SHIFT))]
    return ThrottleStatus(value=value, current=current, since_boot=since)


def parse_loadavg(raw: str) -> tuple[float, float, float]:
    """``"0.15 0.20 0.18 1/234 5678"`` → ``(0.15, 0.20, 0.18)``."""
    parts = raw.split()
    return float(parts[0]), float(parts[1]), float(parts[2])


# --- reading -------------------------------------------------------------------------

def read_cpu_temp(sysfs_path: Path = SYSFS_TEMP, run: Runner = run_command) -> float:
    """CPU temperature in °C: sysfs first, ``vcgencmd measure_temp`` only as a fallback."""
    try:
        return parse_sysfs_temp(Path(sysfs_path).read_text())
    except (OSError, ValueError) as sysfs_err:
        try:
            return parse_vcgencmd_temp(run(["vcgencmd", "measure_temp"]))
        except FileNotFoundError as vc_err:
            raise TempReadError(f"sysfs: {sysfs_err}; vcgencmd не встановлено") from vc_err
        except (OSError, ValueError, subprocess.SubprocessError) as vc_err:
            raise TempReadError(
                f"sysfs: {sysfs_err}; vcgencmd: {vc_err or type(vc_err).__name__}"
            ) from vc_err


def read_throttled(run: Runner = run_command) -> Optional[ThrottleStatus]:
    """Decoded ``get_throttled``, or ``None`` when ``vcgencmd`` isn't installed.

    Any other failure (non-zero exit, garbage output) raises — the caller reports it."""
    try:
        out = run(["vcgencmd", "get_throttled"])
    except FileNotFoundError:
        return None
    return decode_throttled(parse_throttled(out))


def read_loadavg(path: Path = LOADAVG) -> tuple[float, float, float]:
    return parse_loadavg(Path(path).read_text())


# --- message -------------------------------------------------------------------------

@dataclass(frozen=True)
class Snapshot:
    """One reading of every source. Each value is ``None`` when its read failed, and its
    ``*_error`` then says why — so a caller renders what it got, never crashes."""
    at: dt.datetime
    temp_c: Optional[float] = None
    temp_error: Optional[str] = None
    throttle: Optional[ThrottleStatus] = None
    throttle_missing: bool = False          # vcgencmd not installed — not an error
    throttle_error: Optional[str] = None
    load: Optional[tuple[float, float, float]] = None
    load_error: Optional[str] = None


def snapshot(
    now: Optional[dt.datetime] = None,
    *,
    sysfs_path: Path = SYSFS_TEMP,
    loadavg_path: Path = LOADAVG,
    run: Runner = run_command,
) -> Snapshot:
    """Read temperature, throttling and load once. Never raises."""
    fields: dict = {"at": now or dt.datetime.now().astimezone()}
    try:
        fields["temp_c"] = read_cpu_temp(sysfs_path, run)
    except TempReadError as e:
        fields["temp_error"] = str(e)
    try:
        status = read_throttled(run)
        fields["throttle"] = status
        fields["throttle_missing"] = status is None
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        fields["throttle_error"] = str(e) or type(e).__name__
    try:
        fields["load"] = read_loadavg(loadavg_path)
    except (OSError, ValueError, IndexError) as e:
        fields["load_error"] = str(e)
    return Snapshot(**fields)


def format_report(snap: Snapshot) -> str:
    """The ``/temp`` message for one snapshot."""
    lines = []
    if snap.temp_c is not None:
        lines.append(f"🌡 CPU: {snap.temp_c:.1f} °C")
    else:
        lines.append(f"❌ Не вдалося прочитати температуру CPU ({snap.temp_error})")

    if snap.throttle_error is not None:
        lines.append(f"❌ Не вдалося прочитати get_throttled ({snap.throttle_error})")
    elif snap.throttle is None:
        lines.append("⚡ Тротлінг: н/д (vcgencmd недоступний)")
    else:
        icon = "⚡" if snap.throttle.ok else "⚠️"
        lines.append(f"{icon} Тротлінг: {snap.throttle.describe()}")

    if snap.load is not None:
        l1, l5, l15 = snap.load
        lines.append(f"📊 Навантаження: {l1:.2f} / {l5:.2f} / {l15:.2f}")
    else:
        lines.append(f"❌ Не вдалося прочитати loadavg ({snap.load_error})")

    lines.append(f"🕒 {snap.at.strftime('%Y-%m-%d %H:%M:%S %Z').rstrip()}")
    return "\n".join(lines)


def build_report(
    now: Optional[dt.datetime] = None,
    *,
    sysfs_path: Path = SYSFS_TEMP,
    loadavg_path: Path = LOADAVG,
    run: Runner = run_command,
) -> str:
    """The ``/temp`` message. Never raises — a failed source becomes its own error line."""
    return format_report(
        snapshot(now, sysfs_path=sysfs_path, loadavg_path=loadavg_path, run=run))


# --- history chart (collectd + rrdtool) ---------------------------------------------
#
# The Pi keeps no temperature history of its own; collectd (deploy/collectd/collectd.conf)
# samples it into two fixed-size RRD files and ``rrdtool graph`` draws the PNG. Nothing
# here stores anything — the bot only asks rrdtool for a picture.

RRD_DIR = Path("/var/lib/collectd/rrd/localhost")
TEMP_RRD = "thermal-thermal_zone0/temperature.rrd"   # DS "value", °C
LOAD_RRD = "load/load.rrd"                           # DS shortterm/midterm/longterm
CHART_TIMEOUT_S = 20
CHART_MAX_HOURS = 168          # collectd's default RRAs keep a week at fine resolution
THROTTLE_LINE_C = 80           # Pi 4 firmware starts throttling the ARM here
WARM_C = 70                    # "getting close" — 10 °C under the throttle line


def temp_level(temp_c: Optional[float]) -> str:
    """``ok`` / ``warm`` / ``hot`` (at or past the throttle line) / ``unknown``."""
    if temp_c is None:
        return "unknown"
    if temp_c >= THROTTLE_LINE_C:
        return "hot"
    if temp_c >= WARM_C:
        return "warm"
    return "ok"
LOAD_SCALE = 10                # load is drawn ×10 against the °C axis; right axis undoes it

BinaryRunner = Callable[[Sequence[str]], bytes]


class ChartError(RuntimeError):
    """The chart can't be drawn; the message is meant for the user as-is."""


def run_binary(argv: Sequence[str], tz: Optional[str] = None) -> bytes:
    """Run ``argv`` and return raw stdout (rrdtool writes the PNG there).

    ``tz`` sets the child's ``TZ`` — rrdtool labels the time axis in local time."""
    if shutil.which(argv[0]) is None:
        raise FileNotFoundError(argv[0])
    env = {**os.environ, "TZ": tz} if tz else None
    proc = subprocess.run(
        list(argv), capture_output=True, timeout=CHART_TIMEOUT_S, check=True, env=env,
    )
    return proc.stdout


def chart_argv(hours: int, rrd_dir: Path = RRD_DIR) -> List[str]:
    """``rrdtool graph`` arguments for the last ``hours`` hours, PNG to stdout.

    Colons inside DEF paths and legend text are escaped — rrdtool splits on them."""
    def esc(s: str) -> str:
        return str(s).replace("\\", "\\\\").replace(":", "\\:")

    temp = esc(Path(rrd_dir) / TEMP_RRD)
    load = esc(Path(rrd_dir) / LOAD_RRD)
    return [
        "rrdtool", "graph", "-",
        "--imgformat", "PNG",
        "--start", f"-{hours}h", "--end", "now",
        "--width", "800", "--height", "300",
        "--title", f"Raspberry Pi — останні {hours} год",
        "--vertical-label", "°C",
        "--right-axis", f"{1 / LOAD_SCALE:g}:0", "--right-axis-label", "load",
        "--slope-mode",
        # Not --rigid: a hotter Pi still extends the axis, but it never stops below the
        # throttle line, so "how far from throttling" is always on the picture.
        "--upper-limit", str(THROTTLE_LINE_C + 5),
        f"DEF:t={temp}:value:AVERAGE",
        f"DEF:tpeak={temp}:value:MAX",
        f"DEF:l={load}:shortterm:AVERAGE",
        f"CDEF:lscaled=l,{LOAD_SCALE},*",
        "VDEF:tlast=t,LAST",
        "VDEF:tmin=t,MINIMUM",
        "VDEF:tavg=t,AVERAGE",
        "VDEF:tmax=tpeak,MAXIMUM",
        "LINE2:t#D9480F:CPU °C",
        "LINE1:lscaled#1C7ED6:load за 1 хв (права вісь)",
        f"HRULE:{THROTTLE_LINE_C}#C92A2A:{THROTTLE_LINE_C} °C — поріг тротлінгу\\n",
        "GPRINT:tlast:зараз %.1lf °C",
        "GPRINT:tmin:мін %.1lf",
        "GPRINT:tavg:сер %.1lf",
        "GPRINT:tmax:макс %.1lf °C\\n",
    ]


def _rrdtool(run: BinaryRunner, argv: Sequence[str]) -> bytes:
    """Run an rrdtool command, turning every expected failure into a ``ChartError``."""
    try:
        return run(argv)
    except FileNotFoundError as e:
        raise ChartError("rrdtool не встановлено (sudo apt install rrdtool).") from e
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or b"").decode(errors="replace").strip() or f"exit {e.returncode}"
        raise ChartError(f"rrdtool {argv[1]} не вдався: {detail}") from e
    except subprocess.TimeoutExpired as e:
        raise ChartError(f"rrdtool {argv[1]} не відповів за {CHART_TIMEOUT_S} с.") from e


def parse_lastupdate(out: str) -> Optional[int]:
    """``rrdtool lastupdate`` → the timestamp of the last REAL sample, or ``None``.

    The output is a DS-name header, a blank line, then ``<ts>: <v1> <v2> …``. A file
    collectd created but never wrote to (its write cache holds the first ~2 min in
    memory) reports its creation time with every value ``U`` — that is "no sample yet",
    not a sample."""
    for line in reversed(out.strip().splitlines()):
        ts, sep, values = line.partition(":")
        if sep and ts.strip().isdigit():
            vals = values.split()
            if not vals or all(v == "U" for v in vals):
                return None
            return int(ts)
    raise ValueError(f"unexpected rrdtool lastupdate output: {out!r}")


def _fmt_ts(ts: int, tz: Optional[str]) -> str:
    when = dt.datetime.fromtimestamp(ts, ZoneInfo(tz)) if tz else dt.datetime.fromtimestamp(ts)
    return when.strftime("%Y-%m-%d %H:%M")


def render_chart(
    hours: int,
    rrd_dir: Path = RRD_DIR,
    run: BinaryRunner = run_binary,
    *,
    tz: Optional[str] = None,
    now: Optional[float] = None,
) -> bytes:
    """PNG of CPU temperature (+ load) over the last ``hours`` hours.

    Raises ``ChartError`` with a user-facing explanation for every expected failure:
    rrdtool missing, collectd not installed / not written anything yet / not writing for
    the whole window (an all-``nan`` chart explains nothing), rrdtool itself failing.
    ``tz`` only formats the "last wrote at" time in those messages."""
    hours = max(1, min(int(hours), CHART_MAX_HOURS))
    for rel in (TEMP_RRD, LOAD_RRD):
        if not (Path(rrd_dir) / rel).is_file():
            raise ChartError(
                f"Немає історії: {Path(rrd_dir) / rel} не знайдено. collectd встановлено "
                "й запущено? (deploy/collectd/collectd.conf, README)"
            )

    out = _rrdtool(run, ["rrdtool", "lastupdate", str(Path(rrd_dir) / TEMP_RRD)])
    try:
        last = parse_lastupdate(out.decode(errors="replace"))
    except ValueError as e:
        raise ChartError(str(e)) from e
    if last is None:
        raise ChartError(
            "collectd уже створив файли, але ще не записав жодного значення: він скидає "
            "дані на диск пачками раз на ~2 хв (кеш запису, щоб берегти SD-карту). "
            "Спробуй за кілька хвилин. Якщо й далі порожньо — systemctl status collectd."
        )
    now = dt.datetime.now().timestamp() if now is None else now
    if last < now - hours * 3600:
        raise ChartError(
            f"За останні {hours} год даних немає: collectd востаннє записав "
            f"{_fmt_ts(last, tz)}. Він працює? systemctl status collectd"
        )

    png = _rrdtool(run, chart_argv(hours, rrd_dir))
    if not png.startswith(b"\x89PNG"):
        raise ChartError("rrdtool повернув не PNG.")
    return png

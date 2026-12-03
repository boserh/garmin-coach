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
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Sequence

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

def build_report(
    now: Optional[dt.datetime] = None,
    *,
    sysfs_path: Path = SYSFS_TEMP,
    loadavg_path: Path = LOADAVG,
    run: Runner = run_command,
) -> str:
    """The ``/temp`` message. Never raises — a failed source becomes its own error line."""
    lines = []
    try:
        lines.append(f"🌡 CPU: {read_cpu_temp(sysfs_path, run):.1f} °C")
    except TempReadError as e:
        lines.append(f"❌ Не вдалося прочитати температуру CPU ({e})")

    try:
        status = read_throttled(run)
        throttle = "н/д (vcgencmd недоступний)" if status is None else status.describe()
        icon = "⚡" if status is None or status.ok else "⚠️"
        lines.append(f"{icon} Тротлінг: {throttle}")
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        lines.append(f"❌ Не вдалося прочитати get_throttled ({e or type(e).__name__})")

    try:
        l1, l5, l15 = read_loadavg(loadavg_path)
        lines.append(f"📊 Навантаження: {l1:.2f} / {l5:.2f} / {l15:.2f}")
    except (OSError, ValueError, IndexError) as e:
        lines.append(f"❌ Не вдалося прочитати loadavg ({e})")

    now = now or dt.datetime.now().astimezone()
    lines.append(f"🕒 {now.strftime('%Y-%m-%d %H:%M:%S %Z').rstrip()}")
    return "\n".join(lines)

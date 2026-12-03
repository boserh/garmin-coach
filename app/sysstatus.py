"""``systemctl show`` for the Bihun services — shared by the admin-only MCP log tools
(``app.mcp_logs``) and the web ``/admin/system`` page.

Lives on its own because ``app.mcp_logs`` imports the optional ``mcp`` SDK, which the web
app must not need. Read-only; no privileges required (``systemctl show`` is unprivileged).
"""
from __future__ import annotations

import datetime as dt
import os
import subprocess
from pathlib import Path
from typing import Callable, List, Optional

# The units journal/status may be asked about. A whitelist, not a pattern: the name goes
# into an argv, and "any unit on the box" (sshd, the tunnel) is not ours to show.
UNITS = (
    "garmin-bot",
    "garmin-admin-bot",
    "garmin-web",
    "garmin-mcp",
    "garmin-mcp-notify",
    "garmin-backup",
)

STATUS_PROPS = ("ActiveState", "SubState", "Result", "NRestarts",
                "ActiveEnterTimestamp", "ExecMainStartTimestamp", "ExecMainStatus",
                "MainPID", "MemoryCurrent", "LoadState")

SYSTEMCTL_TIMEOUT_S = 20
PROC = Path("/proc")
# A process tree whose youngest member started this long after the main process was
# reloaded in place (gunicorn's SIGHUP rolls its workers; systemd never notices).
RELOAD_GAP_S = 60

Run = Callable[[list], subprocess.CompletedProcess]


def run(argv: list) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT_S,
        errors="replace", check=False,
    )


def parse_show(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key] = value
    return out


def _children(pid: int, proc: Path) -> List[int]:
    kids = []
    for task in (proc / str(pid) / "task").glob("*"):
        try:
            kids += [int(c) for c in (task / "children").read_text().split()]
        except (OSError, ValueError):
            continue
    return kids


def process_tree(pid: int, proc: Path = PROC) -> List[int]:
    """``pid`` and every descendant still alive, from ``/proc`` (no privileges needed)."""
    seen, todo = [], [pid]
    while todo:
        p = todo.pop()
        if p in seen or not (proc / str(p)).is_dir():
            continue
        seen.append(p)
        todo += _children(p, proc)
    return seen


def rss_bytes(pids: List[int], proc: Path = PROC) -> Optional[int]:
    """Summed ``VmRSS`` of ``pids``; ``None`` if none could be read."""
    total, found = 0, False
    for p in pids:
        try:
            for line in (proc / str(p) / "status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    total += int(line.split()[1]) * 1024
                    found = True
                    break
        except (OSError, ValueError, IndexError):
            continue
    return total if found else None


def _boot_time(proc: Path) -> Optional[float]:
    try:
        for line in (proc / "stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def start_time(pid: int, proc: Path = PROC) -> Optional[float]:
    """Epoch seconds the process started (``/proc/<pid>/stat`` field 22 + boot time)."""
    boot = _boot_time(proc)
    try:
        stat = (proc / str(pid) / "stat").read_text()
        # comm (field 2) may hold spaces/parens: split after its closing paren.
        fields = stat[stat.rindex(")") + 2:].split()
        ticks = int(fields[19])          # field 22 overall = index 19 after comm/state
    except (OSError, ValueError, IndexError):
        return None
    if boot is None:
        return None
    return boot + ticks / os.sysconf("SC_CLK_TCK")


def _fmt(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


def unit_status(name: str, run: Run = run, proc: Path = PROC) -> dict[str, str]:
    """``systemctl show`` properties of one unit (``name`` includes ``.service``).

    ``MemoryCurrent`` comes back humanised; a unit not installed here reads
    ``LoadState=not-found``. Raises ``FileNotFoundError`` when there is no systemctl.

    Two gaps are filled from ``/proc`` when the unit has a main process:

    * ``MemoryCurrent`` — systemd only knows it with the memory cgroup on, and Raspberry
      Pi OS boots with ``cgroup_disable=memory``, so it reads ``[not set]``. The summed
      RSS of the process tree stands in, marked "(RSS)".
    * ``ReloadedAt`` — set when the youngest process of the tree started well after the
      main one: a reload in place (``garmin-web`` is SIGHUP'd on deploy, its gunicorn
      master stays). ``ActiveEnterTimestamp`` alone would date the running code to the
      last full restart."""
    proc_ = run(["systemctl", "show", name, "--property=" + ",".join(STATUS_PROPS)])
    props = parse_show(proc_.stdout)
    if not props:
        return {"error": proc_.stderr.strip()[:300]}
    mem = props.get("MemoryCurrent", "")
    if mem.isdigit():
        props["MemoryCurrent"] = f"{int(mem) / 1_048_576:.1f} MiB"

    main_pid = props.get("MainPID", "0")
    if main_pid.isdigit() and int(main_pid) > 0:
        tree = process_tree(int(main_pid), proc)
        if tree and not mem.isdigit():
            rss = rss_bytes(tree, proc)
            if rss is not None:
                props["MemoryCurrent"] = f"{rss / 1_048_576:.1f} MiB (RSS)"
        starts = [t for t in (start_time(p, proc) for p in tree) if t is not None]
        main_start = start_time(int(main_pid), proc)
        if starts and main_start is not None and max(starts) - main_start > RELOAD_GAP_S:
            props["ReloadedAt"] = _fmt(max(starts))
    return props

"""``systemctl show`` for the Bihun services — shared by the admin-only MCP log tools
(``app.mcp_logs``) and the web ``/admin/system`` page.

Lives on its own because ``app.mcp_logs`` imports the optional ``mcp`` SDK, which the web
app must not need. Read-only; no privileges required (``systemctl show`` is unprivileged).
"""
from __future__ import annotations

import subprocess
from typing import Callable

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


def unit_status(name: str, run: Run = run) -> dict[str, str]:
    """``systemctl show`` properties of one unit (``name`` includes ``.service``).

    ``MemoryCurrent`` comes back humanised; a unit not installed here reads
    ``LoadState=not-found``. Raises ``FileNotFoundError`` when there is no systemctl."""
    proc = run(["systemctl", "show", name, "--property=" + ",".join(STATUS_PROPS)])
    props = parse_show(proc.stdout)
    mem = props.get("MemoryCurrent", "")
    if mem.isdigit():
        props["MemoryCurrent"] = f"{int(mem) / 1_048_576:.1f} MiB"
    return props or {"error": proc.stderr.strip()[:300]}

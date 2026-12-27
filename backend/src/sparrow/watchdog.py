"""Is everything up? Run every minute by a systemd timer on the office machine.

    uv run --frozen python -m sparrow.watchdog

The in-process alerts (`alerts`, fired from `telemetry`) cannot report the
one failure that matters most: the process itself being gone. This checks
from outside — the office, gateway and workshop health routes, and how full
the disk is — and posts to the same Discord webhook.

One run is one look, so what it knows between runs is kept in a small state
file (`logs/watchdog.json`):

- a check must fail **twice in a row** before it alerts, so a deploy's
  restart is not an incident;
- a check that stays down is reminded about once an hour, not every minute;
- a check that comes back says so, with how long it was down.

UptimeRobot (or any outside pinger) on the public URL covers the case this
cannot: the whole machine, or its network, gone.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
import urllib.request
from pathlib import Path
from typing import Callable

from dotenv import load_dotenv

from sparrow import alerts

ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "logs" / "watchdog.json"
FAILS_BEFORE_ALERT = 2
REMIND_S = 3600
DISK_LIMIT = 0.80


def _get(url: str) -> str | None:
    """None when healthy, else why not."""
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return None if r.status == 200 else f"HTTP {r.status}"
    except Exception as e:  # noqa: BLE001 — any failure to answer is "down"
        return f"{type(e).__name__}: {e}"


def checks() -> dict[str, Callable[[], str | None]]:
    office = os.environ.get("SPARROW_OFFICE_URL", "http://127.0.0.1:8000").rstrip("/")
    gateway = os.environ.get("SPARROW_GATEWAY_URL", "http://127.0.0.1:8001").rstrip("/")
    workshop = os.environ.get("WORKSHOP_URL", "http://127.0.0.1:8100").rstrip("/")

    def disk() -> str | None:
        u = shutil.disk_usage(ROOT)
        used = u.used / u.total
        return None if used < DISK_LIMIT else (
            f"{used:.0%} used, {u.free / 1e9:.1f} GB free (alert at {DISK_LIMIT:.0%})")

    out = {
        "office": lambda: _get(f"{office}/health"),
        "gateway": lambda: _get(f"{gateway}/health"),
        "workshop": lambda: _get(f"{workshop}/health"),
        "disk": disk,
    }
    if os.environ.get("SPARROW_ROOMS", "").strip():
        del out["workshop"]         # each project has its own, while it needs one
    return out


def _load() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def step(state: dict, results: dict[str, str | None], now: float) -> list[str]:
    """Advance the state by one look; return the messages to send."""
    out: list[str] = []
    for name, problem in results.items():
        s = state.setdefault(name, {"fails": 0})
        if problem is None:
            if s.get("alerted"):
                down = int((now - s.get("since", now)) / 60)
                out.append(alerts.format_alert(f"Recovered: {name}", f"was down about {down} min",
                                               icon="🟢"))
            state[name] = {"fails": 0}
            continue
        s["fails"] += 1
        s.setdefault("since", now)
        if s["fails"] < FAILS_BEFORE_ALERT:
            continue
        if now - s.get("alerted", float("-inf")) >= REMIND_S:
            again = " (still)" if s.get("alerted") else ""
            out.append(alerts.format_alert(f"Down{again}: {name}", problem))
            s["alerted"] = now
    return out


def main() -> int:
    load_dotenv(ROOT / "backend" / ".env")
    state = _load()
    results = {name: check() for name, check in checks().items()}
    for message in step(state, results, time.time()):
        alerts.deliver(message, wait=True)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state), encoding="utf-8")
    bad = {k: v for k, v in results.items() if v}
    print("ok" if not bad else "; ".join(f"{k}: {v}" for k, v in bad.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())

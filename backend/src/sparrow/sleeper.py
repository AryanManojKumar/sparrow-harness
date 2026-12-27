"""Switches this machine off when nobody needs it. Run each minute by a timer.

    uv run --frozen python -m sparrow.sleeper

Azure charges for a machine until it is *deallocated*; shutting it down from the
inside keeps the meter running. So this asks Azure, as the machine itself: its
identity may do that one thing to this one machine and nothing else
(deploy/azure). Only with SPARROW_SLEEP=azure.

It never stops a running build or edit, whatever else is true. It also tells the
front door (`cloudflare/front`) that the machine is well, and hears back when the
day's or the month's hours are used up. The front door can switch the machine off
too, so either one failing does not leave it running for good.

`touch logs/stay-awake` keeps the machine on for four hours, for whoever is
working on it.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

from sparrow import alerts, awake, vault

ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "logs" / "sleeper.json"
STAY = ROOT / "logs" / "stay-awake"
STAY_FOR = 4 * 3600
LOST_FOR = 30 * 60          # an office that answers nothing for this long is not building
SETTLE = 5.0
METADATA = "http://169.254.169.254/metadata"
AZURE = "https://management.azure.com"


def _call(url: str, *, method: str = "GET", headers: dict | None = None,
          body: bytes | None = None, timeout: float = 10) -> bytes:
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"User-Agent": "sparrow/1.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def activity() -> dict | None:
    office = os.environ.get("SPARROW_OFFICE_URL", "http://127.0.0.1:8000").rstrip("/")
    try:
        said = json.loads(_call(f"{office}/activity"))
        return {"busy": bool(said["busy"]), "idle": float(said["idle_seconds"])}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def pulse(now: dict | None) -> bool:
    """Tell the front door. True when it says the hours are used up."""
    front = os.environ.get("SPARROW_FRONT_URL", "").strip().rstrip("/")
    secret = os.environ.get("SPARROW_FRONT_SECRET", "").strip()
    if not front or not secret:
        return False
    body = json.dumps({"busy": bool(now and now["busy"]), "well": now is not None}).encode()
    try:
        said = json.loads(_call(
            f"{front}/_sparrow/pulse", method="POST", body=body,
            headers={**vault.stamp("POST", "/_sparrow/pulse", body, secret=secret),
                     "Content-Type": "application/json"}))
        return said.get("close") is True
    except (OSError, ValueError, AttributeError):
        return False


def decide(now: dict | None, lost: float, over: bool, after: float) -> str:
    """Why to switch off, or "". Pure."""
    if now is None:
        return "the office stopped answering" if lost >= LOST_FOR else ""
    if now["busy"]:
        return ""
    if over:
        return "today's hours are used up"
    return "nobody is here" if now["idle"] >= after else ""


def deallocate() -> None:
    who = {"Metadata": "true"}
    token = json.loads(_call(f"{METADATA}/identity/oauth2/token?api-version=2018-02-01"
                             f"&resource={AZURE}/", headers=who))["access_token"]
    me = json.loads(_call(f"{METADATA}/instance/compute?api-version=2021-02-01",
                          headers=who))["resourceId"]
    _call(f"{AZURE}{me}/deallocate?api-version=2024-07-01", method="POST", body=b"", timeout=30,
          headers={"Authorization": f"Bearer {token}"})


def _stay() -> bool:
    try:
        return time.time() - STAY.stat().st_mtime < STAY_FOR
    except OSError:
        return False


def main() -> int:
    load_dotenv(ROOT / "backend" / ".env")
    now = activity()
    over = pulse(now)
    try:
        lost_since = json.loads(STATE.read_text(encoding="utf-8")).get("lost_since")
    except (OSError, ValueError, AttributeError):
        lost_since = None
    # After a boot the file still says when the machine was last lost.
    booted = time.time() - time.monotonic() if sys.platform == "linux" else 0
    lost_since = None if now else max(lost_since or time.time(), booted)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"lost_since": lost_since}), encoding="utf-8")
    if os.environ.get("SPARROW_SLEEP", "").strip().lower() != "azure" or _stay():
        return 0

    after = max(5.0, float(os.environ.get("SPARROW_SLEEP_AFTER_MIN") or 15)) * 60
    lost = time.time() - lost_since if lost_since else 0.0
    if over:
        awake.close("today's hours are used up")      # what runs may finish; nothing new
    why = decide(now, lost, over, after)
    if not why:
        return 0
    # Shut the door, then look again: a build may have started a moment ago.
    awake.close(why)
    time.sleep(SETTLE)
    now = activity()
    if not decide(now, lost, over, after):
        awake.reopen()
        return 0
    print(f"switching off: {why}", flush=True)
    try:
        deallocate()
    except (OSError, ValueError, KeyError) as e:
        awake.reopen()
        alerts.notify("sleeper", "The server could not switch itself off",
                      f"It keeps costing money until someone does. {type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

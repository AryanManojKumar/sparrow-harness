"""Tell a person when something breaks, without anyone reading the logs.

`telemetry` already writes every error, failed run and 5xx to JSONL; nobody
was told about any of them. This sends the ones worth waking up for to a
Discord channel (`SPARROW_ALERT_WEBHOOK`, a webhook URL — a credential, so it
lives in backend/.env only). Unset, alerts are only logged.

The same channel hears of every site: started, first version ready, stopped by
its owner (`api._tell_build`).

Three rules keep it usable:

- **Grouped.** One message per kind of problem per window
  (`SPARROW_ALERT_QUIET_S`, default 15 min); the next one says how many were
  folded into it. A provider outage is one alert, not two hundred.
- **Thresholds where one is noise.** `notify(..., at=3, within=600)`. Not for
  model calls: the first refusal is told, since the visitor saw it fail.
- **Never in the way.** Sent from a background thread with a short timeout;
  a slow or broken webhook can neither fail nor delay the request that saw
  the error. And every secret value in the environment is blanked from the
  text before it leaves — an exception message can quote a header or a URL.
"""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import urllib.request
from collections import deque

QUIET_S = 900
DISCORD_LIMIT = 1900            # Discord rejects content over 2000 characters
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|WEBHOOK|CLIENT_ID", re.I)

_lock = threading.Lock()
_last: dict[str, float] = {}           # key -> when it was last sent
_folded: dict[str, int] = {}           # key -> occurrences since then
_seen: dict[str, deque] = {}           # key -> recent timestamps, for thresholds


def _quiet() -> float:
    try:
        return float(os.environ.get("SPARROW_ALERT_QUIET_S", QUIET_S))
    except ValueError:
        return QUIET_S


def scrub(text: str) -> str:
    """Blank every secret-looking environment value out of `text`."""
    for name, value in os.environ.items():
        if value and len(value) >= 8 and _SECRET_NAME.search(name):
            text = text.replace(value, f"[{name}]")
    return text


def _post(url: str, content: str) -> None:
    body = json.dumps({"content": content, "allowed_mentions": {"parse": []}}).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"content-type": "application/json",
                                          "user-agent": "sparrow-alerts"})
    try:
        urllib.request.urlopen(req, timeout=5).close()
    except (OSError, socket.timeout, ValueError):
        pass  # an alert that cannot be delivered must not become a second failure


def notify(key: str, title: str, detail: str = "", *, at: int = 1,
           within: float = 600, now: float | None = None) -> bool:
    """Send one alert for `key` unless it is inside its quiet window.

    `at`/`within`: only alert once `key` has happened `at` times in `within`
    seconds. Returns whether a message was sent (for tests and callers).
    """
    now = time.time() if now is None else now
    with _lock:
        if at > 1:
            q = _seen.setdefault(key, deque())
            q.append(now)
            while q and now - q[0] > within:
                q.popleft()
            if len(q) < at:
                return False
        if now - _last.get(key, float("-inf")) < _quiet():
            _folded[key] = _folded.get(key, 0) + 1
            return False
        folded = _folded.pop(key, 0)
        _last[key] = now
    deliver(format_alert(title, detail, folded=folded))
    return True


def format_alert(title: str, detail: str = "", *, folded: int = 0, icon: str = "🔴") -> str:
    """The Discord message: title, machine and time, then the detail as code —
    scrubbed of secrets and clipped to what Discord accepts."""
    head = f"**{title}**" + (f"  (+{folded} more since the last alert)" if folded else "")
    host = socket.gethostname()
    content = scrub(f"{icon} {head}\n`{host}` · {time.strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
                    + (f"```\n{detail.strip()}\n```" if detail.strip() else ""))
    if len(content) > DISCORD_LIMIT:
        content = content[:DISCORD_LIMIT - 4].rstrip() + "\n```"
    return content


def deliver(content: str, *, wait: bool = False) -> None:
    """Send to the webhook, if one is set. In the background by default; a
    short-lived process (the watchdog) waits, or it would exit first."""
    url = os.environ.get("SPARROW_ALERT_WEBHOOK", "").strip()
    if not url:
        return
    if wait:
        _post(url, content)
    else:
        threading.Thread(target=_post, args=(url, content), daemon=True).start()


def reset() -> None:
    """Forget every window. For tests."""
    with _lock:
        _last.clear()
        _folded.clear()
        _seen.clear()

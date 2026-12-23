"""Where a built site is shown: on an address of its own, never the console's.

A built site is JavaScript a model wrote, from a stranger's prompt and other
people's web pages. On the console's address it ran as whoever was looking at
it: a `fetch('/api/…')` from the page carried their session. So every project's
preview lives on its own host, `p-<key>.<preview domain>`, and the browser
keeps it apart from the console and from every other project's preview.

The key is what grants access, because the session cookie must not reach that
host. It sits in the host name rather than a cookie or a query string so that
the page's own scripts, images and links carry it with no help, and so that it
works in an iframe in browsers that block third-party cookies. It is an HMAC
over the project and the day: nothing is stored, it opens that one project
read-only, and it stops working after one to two days.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from urllib.parse import urlsplit

DAY = 86400
# The console's server sends the first label of the host it was asked for.
HEADER = "x-sparrow-preview-key"
DEFAULT_URL = "http://localhost:3000"      # p-….localhost needs no DNS


def _key(pid: str, day: int) -> str | None:
    secret = os.environ.get("GATEWAY_SECRET", "")
    if len(secret) < 32:
        return None
    # ":" cannot occur in a project id, nor in the bodies `gateway` signs with
    # the same secret, so neither signature can stand in for the other.
    mac = hmac.new(secret.encode(), f"preview:{pid}:{day}".encode(), hashlib.sha256).digest()
    return "p-" + base64.b32encode(mac[:20]).decode().lower()     # 34 of a label's 63


def url(pid: str) -> str | None:
    """The preview's address, for someone already allowed to see the project."""
    key = _key(pid, int(time.time() // DAY))
    if key is None:
        return None
    base = urlsplit(os.environ.get("SPARROW_PREVIEW_URL", "").strip() or DEFAULT_URL)
    return f"{base.scheme}://{key}.{base.netloc}/projects/{pid}/preview/"


def showcase() -> dict[str, str]:
    """The sites anyone may open from the landing page, as {public name: project}.

    `SPARROW_SHOWCASE=umbra-flats=<project id>,kettle-kiln=<project id>`. A list
    the server's owner writes, not a flag on the project: `access.json`'s
    `shared` shows a project to signed-in users, and must not quietly come to
    mean the whole internet."""
    pairs = (item.partition("=") for item in os.environ.get("SPARROW_SHOWCASE", "").split(","))
    return {name.strip(): pid.strip() for name, _, pid in pairs if name.strip() and pid.strip()}


def valid(pid: str, key: str) -> bool:
    today = int(time.time() // DAY)
    return any(k is not None and hmac.compare_digest(k.encode(), key.lower().encode())
               for k in (_key(pid, today), _key(pid, today - 1)))

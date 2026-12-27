"""Every browser Sparrow opens is opened here.

Playwright starts Chromium with Chromium's own sandbox off. That sandbox is what
keeps a page that breaks the browser from becoming a program on this machine, so
it is always on here, and there is no fallback: a machine where it does not work
is reported by `preflight`, not quietly served.

The one exception is a room (`workshop/room.py`): a container has no namespaces to
give, so there the browser runs as a user who can touch nothing, in a container
that holds one project. Only that launcher sets SPARROW_BROWSER=room.
"""
from __future__ import annotations

import os
import sys

# Loopback goes through the proxy too (Chromium skips it by default), and video
# calls may not open connections of their own around it.
_GUARDED = ["--proxy-bypass-list=<-loopback>",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]


def launch(pw, *, proxy: str | None = None, args: list[str] | None = None, **kw):
    """`proxy`: the address from `egress.proxy()`. Give one to any browser that
    opens a page from outside or renders something a model wrote."""
    args = list(args or [])
    if proxy:
        args += _GUARDED
        kw["proxy"] = {"server": proxy}
    alone = (os.environ.get("SPARROW_BROWSER") == "room" and sys.platform == "linux"
             and os.getuid() != 0)
    if alone:
        # A container's shared memory is 64 MB, too little for a long page.
        args.append("--disable-dev-shm-usage")
    return pw.chromium.launch(chromium_sandbox=not alone, args=args, **kw)

"""Keep the office small while it works on pictures (`deploy/load` measures it).

`one_picture`: held around anything that opens or saves a full-size picture. Every
build did that by itself, six at a time: a picture is 30 MB and more once open, so
five builds took the office from 130 MB to 880; and twenty filled both processors,
so that people waited 15 seconds for a page. In turn, one processor stays free.

`start`: Python frees what a build used, and Linux's allocator keeps it for later.
On a machine of 1 GB the office grew with every build until it was killed.
"""
from __future__ import annotations

import functools
import sys
import threading
import time

EVERY = 15.0
one_picture = threading.RLock()


def in_turn(work):
    @functools.wraps(work)
    def inner(*a, **kw):
        with one_picture:
            return work(*a, **kw)
    return inner


def start() -> None:
    if sys.platform != "linux":
        return
    import ctypes
    try:
        trim = ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):       # not glibc
        return

    def loop() -> None:
        while True:
            time.sleep(EVERY)
            trim(0)
    threading.Thread(target=loop, name="memory", daemon=True).start()

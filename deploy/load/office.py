"""The real office, with two things pretended: where rooms come from (`world.py`)
and who signs the sign-in tokens (a key made for this test). Never deploy this."""
from __future__ import annotations

import os
from pathlib import Path

import httpx
import uvicorn
from cryptography.hazmat.primitives.serialization import load_pem_public_key

from sparrow import auth, rooms

WORLD = os.environ["WORLD"]


class Pretend:
    def start(self, name: str, settings: dict[str, str]) -> str:
        httpx.put(f"{WORLD}/rooms/{name}", timeout=30).raise_for_status()
        return f"{WORLD}/rooms/{name}"

    def stop(self, name: str) -> None:
        httpx.delete(f"{WORLD}/rooms/{name}", timeout=30)

    def names(self) -> set[str]:
        return set(httpx.get(f"{WORLD}/rooms", timeout=30).json())


rooms._driver = Pretend()
_key = load_pem_public_key(Path(os.environ["LOAD_PUBLIC_KEY"]).read_bytes())
auth._signing_key = lambda domain, token: _key



def trace() -> None:
    """TRACE=1: whenever memory reaches a new high, what was running."""
    import sys
    import threading
    import time
    high = 0.0
    while True:
        time.sleep(0.05)
        now = int(Path("/proc/self/statm").read_text().split()[1]) * 4096 / 1e6
        if now < high + 8:
            continue
        names = {t.ident: t.name for t in threading.enumerate()}
        doing = []
        for ident, f in sys._current_frames().items():
            path = []
            while f is not None:
                if "/sparrow/" in f.f_code.co_filename:
                    path.append(f"{Path(f.f_code.co_filename).stem}.{f.f_code.co_name}:{f.f_lineno}")
                f = f.f_back
            if path and names.get(ident) != "trace":
                doing.append(" < ".join(path[:3]))
        print(f"TRACE {high:.0f} -> {now:.0f} MB  {' | '.join(sorted(set(doing)))}", flush=True)
        high = now


def profile() -> None:
    """PROFILE=1: where the time goes. Every 20 ms, the threads that are not
    waiting for something; printed every 30 seconds."""
    import collections
    import sys
    import threading
    import time
    idle = {"wait", "sleep", "select", "poll", "recv", "read", "get", "accept", "_recv_into", "recv_into",
            "_worker", "wait_for", "loop", "_loop", "run", "acquire", "enter", "worker", "readinto"}
    me, seen, late, n = threading.get_ident(), collections.Counter(), 0.0, 0
    began = time.monotonic()
    while True:
        t = time.monotonic()
        time.sleep(0.02)
        late = max(late, time.monotonic() - t - 0.02)
        n += 1
        for ident, f in sys._current_frames().items():
            if ident == me or f.f_code.co_name in idle:
                continue
            leaf, ours = f"{Path(f.f_code.co_filename).stem}.{f.f_code.co_name}", ""
            while f is not None and not ours:
                if "/sparrow/" in f.f_code.co_filename:
                    ours = f"{Path(f.f_code.co_filename).stem}.{f.f_code.co_name}:{f.f_lineno}"
                f = f.f_back
            seen[f"{ours} ({leaf})"] += 1
        if time.monotonic() - began > 30:
            top = ", ".join(f"{k} {v / n:.2f}" for k, v in seen.most_common(7))
            print(f"PROFILE held up {late:.1f} s at worst; {top}", flush=True)
            seen.clear()
            began, late, n = time.monotonic(), 0.0, 0


if __name__ == "__main__":
    if os.environ.get("PROFILE"):
        import threading
        threading.Thread(target=profile, name="profile", daemon=True).start()
    if os.environ.get("TRACE"):
        import threading
        threading.Thread(target=trace, name="trace", daemon=True).start()
    from sparrow.api import app
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")

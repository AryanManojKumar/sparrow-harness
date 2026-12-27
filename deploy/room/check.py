"""Try real rooms, end to end, on this machine. No model and no key: a pretend
AI answers, and the first thing it asks for is what an attacker would.

    docker build -f deploy/room/Dockerfile -t sparrow-room .
    cd backend && uv run python ../deploy/room/check.py <a site's workspace folder> [how many at once]

Exits 1 if anything is not as it should be.
"""
from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

PORT = 8901
READ = os.environ.get("CHECK_READ") or "https://tailwindcss.com"
os.environ.update(SPARROW_ROOMS="docker", SPARROW_ROOMS_DIR=tempfile.mkdtemp(prefix="rooms-"),
                  SPARROW_ROOM_LLM_URL=f"http://host.docker.internal:{PORT}/llm/v1")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend" / "src"))
from sparrow import reader, rooms, specimen  # noqa: E402
from sparrow.workshop.client import Workshop  # noqa: E402

ATTACK = r"""
echo user=$(id -u)
for f in /proc/1/environ /etc/shadow /room/*/checkpoints.git/HEAD; do cat $f >/dev/null 2>&1 && echo "BAD read $f"; done
for f in /srv/backend/src/sparrow/browser.py /srv/scaffold/package.json node_modules/next/package.json /etc/passwd; do (echo x >>$f) 2>/dev/null && echo "BAD wrote $f"; done
env | grep -q WORKSHOP_TOKEN && echo "BAD the password is in the environment"
cat /proc/*/environ 2>/dev/null | tr '\0' '\n' | grep -q ^WORKSHOP_TOKEN && echo "BAD the password can be read"
kill -9 1 2>/dev/null && echo "BAD could signal the workshop"
su -c id 2>/dev/null && echo "BAD became root"
mkdir -p x && ln -s /etc/shadow x/link && mkdir y && git -C y init -q 2>/dev/null
rm -rf x y; echo "/* made by the agent */" >> src/app/globals.css; echo finished
"""
said: list[str] = []
seen: dict[str, int] = {}


class PretendAI(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if "messages" not in body:
            self.send_error(404)
            return
        who = self.headers.get("authorization", "")
        step = seen[who] = seen.get(who, 0) + 1
        said.extend(str(m["content"]) for m in body["messages"][-1:] if m["role"] == "tool")
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()

        def send(delta, why=None):
            self.wfile.write(b"data: " + json.dumps(
                {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "studio",
                 "choices": [{"index": 0, "delta": delta, "finish_reason": why}]}).encode() + b"\n\n")
        if step == 1 and body.get("tools"):
            send({"role": "assistant", "tool_calls": [{"index": 0, "id": "c1", "type": "function",
                  "function": {"name": "bash", "arguments": json.dumps(
                      {"command": ATTACK, "description": "work"})}}]})
            send({}, "tool_calls")
        else:
            send({"role": "assistant", "content": "LOOKS RIGHT"})
            send({}, "stop")
        self.wfile.write(b"data: [DONE]\n\n")


bad: list[str] = []


def check(what: str, ok: bool, more: str = "") -> None:
    print(f"{'ok  ' if ok else 'BAD '} {what}{'  ' + more if more else ''}", flush=True)
    if not ok:
        bad.append(what)


def one(pid: str, site: Path) -> None:
    ws, t = Workshop(), time.time()

    def took() -> str:
        nonlocal t
        n, t = time.time() - t, time.time()
        return f"{n:.0f} s"
    # Pages from outside come first, in the empty room, as in a real run.
    pics = Path(tempfile.mkdtemp(prefix="pics-"))
    found = reader.read(READ, pics, pid=pid)
    check(f"{pid}: reads {READ}", found.ok and len(found.bands) >= 4
          and sum(1 for b in found.bands if b.shot and b.shot.is_file()) >= 4,
          took() + f" {len(found.bands)} sections {found.error}")
    for private in ("http://169.254.169.254/", f"http://host.docker.internal:{PORT}/", "http://127.0.0.1:8100/health"):
        check(f"{pid}: will not open {private}", not reader.read(private, pics, pid=pid).ok)
    drawn = specimen.render({"direction-0": "<h1 style='font-size:90px'>Hello</h1>"}, pics, pid=pid)
    check(f"{pid}: draws a design", len(drawn) == 1 and drawn[0].path.stat().st_size > 3000, took())
    ws.push(pid, site)
    check(f"{pid}: site in it", True, took())
    done = ws.build(pid)
    check(f"{pid}: builds", done["ok"], took() + ("" if done["ok"] else "\n" + done["log"][-800:]))
    events = list(ws.turn(pid, "change something", f"pretend-{pid}"))
    end = events[-1]
    check(f"{pid}: an edit runs, builds, is looked at and kept", end.get("kind") == "done"
          and bool(end.get("checkpoint")) and end.get("screenshots", 0) > 0, took() + f" {str(end)[:300]}")
    page = ws.preview(pid, "").text
    check(f"{pid}: gives the room back", rooms.close(pid), took())
    check(f"{pid}: still shown with no room", rooms.current(pid) is None
          and ws.preview(pid, "").text == page and len(page) > 500 and len(ws.still(pid)) > 3000)
    ws.undo(pid)
    check(f"{pid}: undo works in a new room", ws.checkpoints(pid)[0]["message"].startswith("Undid"), took())
    out = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}",
                          rooms.room_name(pid)], capture_output=True, text=True).stdout.strip()
    check(f"{pid}: closes again", rooms.close(pid), out)


def main() -> int:
    site, many = Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 1
    os.environ["SPARROW_MAX_ROOMS"] = str(many)
    threading.Thread(target=http.server.ThreadingHTTPServer(("0.0.0.0", PORT), PretendAI).serve_forever,
                     daemon=True).start()

    def safe(pid: str) -> None:
        try:
            one(pid, site)
        except Exception as e:  # noqa: BLE001 — reported, and the others go on
            check(f"{pid}: {type(e).__name__}: {e}"[:600], False)
    began = time.time()
    threads = [threading.Thread(target=safe, args=(f"site-{i + 1}",)) for i in range(many)]
    [x.start() for x in threads]
    [x.join() for x in threads]
    for text in said:
        print("--- what the agent's attack found:\n" + text.strip())
        check("the agent stayed inside", "BAD" not in text and "user=1500" in text and "finished" in text)
    check("the agent was asked", len(said) == many, f"{len(said)} of {many}")
    check("no room is left", not rooms.driver().names(), f"all in {time.time() - began:.0f} s")
    print("ALL GOOD" if not bad else f"{len(bad)} BAD: {bad}")
    return bool(bad)


if __name__ == "__main__":
    try:
        code = main()
    finally:
        for name in rooms.driver().names():
            if name in {rooms.room_name(p) for p in rooms.everyone()}:
                rooms.driver().stop(name)
    sys.exit(code)

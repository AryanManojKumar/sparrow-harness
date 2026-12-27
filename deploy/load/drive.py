"""The people. Each signs in as somebody else, makes a site and watches it being
built, as the console does; and `watchers` more look around while they wait.

    python drive.py <builders> <watchers> [seconds before giving up]
"""
from __future__ import annotations

import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path

import httpx
import jwt

OFFICE = "http://127.0.0.1:8000"
KEY = Path(os.environ["LOAD_PRIVATE_KEY"]).read_text()
RUN = f"{int(time.time()) % 100000}"
quick: list[float] = []             # how long a small request took, while all this went on
slow: list[tuple[float, str]] = []
errors: dict[str, int] = {}
done = asyncio.Event()


def client(who: str, n: int) -> httpx.AsyncClient:
    now = int(time.time())
    token = jwt.encode({"sub": f"load|{who}", "iss": "https://load.test/", "aud": "load",
                        "iat": now, "exp": now + 86400}, KEY, "RS256", headers={"kid": "load"})
    return httpx.AsyncClient(base_url=OFFICE, timeout=httpx.Timeout(60, read=120), headers={
        "authorization": f"Bearer {token}", "x-sparrow-client-ip": f"10.1.{n // 250}.{n % 250 + 1}"})


def failed(what: str) -> None:
    errors[what] = errors.get(what, 0) + 1


async def get(c: httpx.AsyncClient, path: str) -> httpx.Response | None:
    t = time.perf_counter()
    try:
        r = await c.get(path)
        if r.status_code >= 400 and r.status_code != 404:
            failed(f"{r.status_code} {path.split('/')[2]}: {r.text[:120]}")
        return r
    except httpx.HTTPError as e:
        failed(f"{type(e).__name__} on a page")
        return None
    finally:
        took = time.perf_counter() - t
        quick.append(took)
        slow.append((took, path))


async def builder(n: int, limit: float) -> dict:
    out = {"n": n, "waited": 0.0, "took": 0.0, "how": "?"}
    async with client(f"b{n}", n) as c:
        await asyncio.sleep(n * 0.3)
        pid, began = f"load-{RUN}-{n}", time.time()
        try:
            r = await c.post("/v1/projects", json={
                "project_id": pid, "product_name": f"Site {n}", "category": "restaurant",
                "offering": "dinner", "audience": "people", "tone": "warm", "primary_action": "Book",
                "urls": [f"https://one-{RUN}-{n}.test", f"https://two-{RUN}-{n}.test"]})
            r.raise_for_status()
            r = await c.post(f"/v1/projects/{pid}/runs")
            r.raise_for_status()
            events = r.json()["links"]["events"]
            last, started = {}, 0.0
            while time.time() - began < limit:
                try:
                    async with c.stream("GET", events) as s:
                        kind = ""
                        async for line in s.aiter_lines():
                            if line.startswith("event: "):
                                kind = line[7:]
                            elif line.startswith("data: "):
                                got = json.loads(line[6:])
                                if kind == "end":
                                    break
                                last = got
                                if not started and got.get("stage") == "sources":
                                    started = time.time()
                    break
                except httpx.HTTPError as e:
                    failed(f"{type(e).__name__} on a stream")
                    await asyncio.sleep(1)
            out |= {"waited": (started or time.time()) - began, "took": time.time() - (started or began),
                    "how": last.get("kind", "?"), "stage": last.get("stage"), "last": str(last.get("message"))[:200]}
            await get(c, f"/v1/projects/{pid}")
            page = await get(c, f"/projects/{pid}/preview/")
            out["page"] = page is not None and page.status_code == 200 and len(page.content) > 10_000
        except (httpx.HTTPError, KeyError) as e:
            text = getattr(getattr(e, "response", None), "text", "")[:200]
            out |= {"how": f"{type(e).__name__}: {e} {text}"}
    print(f"{time.strftime('%H:%M:%S')}  {out}", flush=True)
    return out


async def watcher(n: int) -> None:
    """Somebody else: opens the list every few seconds."""
    async with client(f"w{n}", 5000 + n) as c:
        await asyncio.sleep(n * 0.05)
        while not done.is_set():
            await get(c, "/v1/projects")
            await asyncio.sleep(5)


async def main(builders: int, watchers: int, limit: float) -> int:
    looking = [asyncio.create_task(watcher(i)) for i in range(watchers)]
    began = time.time()
    async def one(i: int) -> dict:
        try:
            return await asyncio.wait_for(builder(i, limit), limit)
        except TimeoutError:
            return {"n": i, "how": "not in time", "waited": limit, "took": limit}
    found = await asyncio.gather(*(one(i) for i in range(builders)))
    done.set()
    await asyncio.gather(*looking)
    good = [f for f in found if f["how"] == "awaiting" and f.get("page")]
    quick.sort()
    say = {"builders": builders, "watchers": watchers, "finished": len(good),
           "minutes": round((time.time() - began) / 60, 1),
           "a_build_s": round(statistics.median(f["took"] for f in good)) if good else None,
           "longest_wait_s": round(max(f["waited"] for f in found)),
           "requests": len(quick), "median_ms": round(quick[len(quick) // 2] * 1000),
           "p95_ms": round(quick[int(len(quick) * .95)] * 1000), "worst_ms": round(quick[-1] * 1000),
           "errors": errors}
    print("slowest:", [(round(a, 1), p) for a, p in sorted(slow, reverse=True)[:5]])
    print("RESULT " + json.dumps(say), flush=True)
    return len(good) != builders


if __name__ == "__main__":
    sys.exit(asyncio.run(main(int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]) if len(sys.argv) > 3 else 3600)))

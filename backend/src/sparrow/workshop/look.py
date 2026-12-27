"""Screenshots of the built export, for the agent to look at what it made.

A build that passes says nothing about the page: the spike's pricing page
compiled cleanly with its check marks invisible on a dark card. The builder
loop in the pipeline already looks after it builds (§6); this is the same step
for the studio, sized for it — the pages a turn touched, not the whole site.

The export is served to the browser from disk through request interception, on
a host that does not exist. Nothing listens on a port and every request that is
not for the export is aborted, so model-written JavaScript in the page cannot
reach the network from here either.
"""

from __future__ import annotations

import base64
import io
import json
import mimetypes
import os
import re
import sys
from pathlib import Path

from PIL import Image

from sparrow.workshop import files, room, store

HOST = "http://studio.invalid"
WIDTH = 1440
TILE = 1800        # css px of page per image, at least
MAX_TILES = 4      # per route; a 10,000px home page gets 4 taller tiles, not 6
SCALE_TO = 900     # px wide after downscaling, enough to read layout and contrast

_PAGE = re.compile(r"^src/app/(?:(.+)/)?page\.(?:tsx|jsx|ts|js|mdx)$")
_BASE = re.compile(r"basePath:\s*[\"']([^\"']+)[\"']")


def base_path(workspace: Path) -> str:
    try:
        m = _BASE.search(files.read_text(workspace, "next.config.ts"))
    except OSError:
        m = None
    return m.group(1).rstrip("/") if m else ""


def routes_for(changed: list[str], limit: int = 2) -> list[str]:
    """The pages worth looking at after these files changed.

    A changed page file is that page. Anything else — a section, a component,
    the styles — shows up on the home page first.
    """
    routes: list[str] = []
    for path in changed:
        m = _PAGE.match(path)
        if m:
            seg = m.group(1) or ""
            # Route groups like (marketing) are not part of the URL.
            seg = "/".join(p for p in seg.split("/") if not p.startswith("("))
            routes.append(f"/{seg}/" if seg else "/")
    if not routes or any(not _PAGE.match(p) for p in changed):
        routes.insert(0, "/")
    out: list[str] = []
    for r in routes:
        if r not in out and "[" not in r:  # dynamic routes have no single page
            out.append(r)
    return (out or ["/"])[:limit]


def _jpeg(png: bytes) -> str:
    im = Image.open(io.BytesIO(png)).convert("RGB")
    if im.width > SCALE_TO:
        im = im.resize((SCALE_TO, round(im.height * SCALE_TO / im.width)))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=72, optimize=True)
    return base64.b64encode(buf.getvalue()).decode()


def _server(export: Path, base: str):
    """The request handler that serves the export from disk and nothing else."""
    def serve(route) -> None:
        url = route.request.url
        if not url.startswith(HOST + base + "/") and url != HOST + base:
            return route.abort()
        rel = url[len(HOST + base):].split("?", 1)[0].split("#", 1)[0].lstrip("/")
        for tried in (rel, f"{rel.rstrip('/')}.html"):
            try:
                f, name = files.open_page(export.parent, f"{export.name}/{tried}")
            except OSError:
                continue
            with f:
                if os.fstat(f.fileno()).st_size > store.MAX_ASSET:      # read whole, into memory
                    return route.fulfill(status=404, body="too large")
                return route.fulfill(body=f.read(), content_type=mimetypes.guess_type(name)[0]
                                     or "application/octet-stream")
        return route.fulfill(status=404, body="not found")

    return serve


def _walk(page) -> None:
    """Scroll the page through once so whileInView entrances settle."""
    height = page.evaluate("document.documentElement.scrollHeight")
    # The longest reference site is under 15,000 px; a page can claim any height.
    for y in range(0, min(height, 90_000), 900):
        page.evaluate(f"window.scrollTo(0, {y})")
        page.wait_for_timeout(80)
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(400)


# Per image: how much of the FILE the reader sees. object-fit: cover crops to
# the box's shape, and every ancestor that clips (overflow other than visible)
# cuts the box down further. Per heading: its rendered size.
_MEASURE = """() => {
  // A site with `scroll-behavior: smooth` animates every scroll below, and
  // elementFromPoint then reads the viewport before it has moved.
  document.documentElement.style.scrollBehavior = 'auto';
  const images = [...document.images].map(i => {
    const r = i.getBoundingClientRect();
    let v = {l: r.left, t: r.top, r: r.right, b: r.bottom};
    for (let e = i.parentElement; e && e !== document.body; e = e.parentElement) {
      const cs = getComputedStyle(e);
      if (cs.overflowX !== 'visible' || cs.overflowY !== 'visible') {
        const p = e.getBoundingClientRect();
        v = {l: Math.max(v.l, p.left), t: Math.max(v.t, p.top),
             r: Math.min(v.r, p.right), b: Math.min(v.b, p.bottom)};
      }
    }
    const area = r.width * r.height;
    const clipped = area ? Math.max(0, v.r - v.l) * Math.max(0, v.b - v.t) / area : 0;
    const rn = i.naturalWidth / (i.naturalHeight || 1), rd = r.width / (r.height || 1);
    const fit = getComputedStyle(i).objectFit === 'cover' ? Math.min(rn, rd) / Math.max(rn, rd) : 1;
    return {src: i.currentSrc || i.src, natural: [i.naturalWidth, i.naturalHeight],
            box: [Math.round(r.width), Math.round(r.height)],
            visible: Math.round(clipped * fit * 100) / 100};
  }).filter(x => x.box[0] > 40 && x.box[1] > 40);
  const headings = [...document.querySelectorAll('h1, h2')].map(h => ({
    tag: h.tagName.toLowerCase(), size: parseFloat(getComputedStyle(h).fontSize),
    text: h.innerText.slice(0, 80)}));
  // Text an image is painted over: the topmost element at the text's centre
  // is a picture that does not contain it. Scrolled to, because
  // elementFromPoint only sees the viewport.
  const covered = [];
  for (const t of document.querySelectorAll('h1, h2, h3, h4, p, li, button')) {
    const text = (t.innerText || '').trim();
    const r0 = t.getBoundingClientRect();
    if (text.length < 3 || r0.width < 8 || r0.height < 8) continue;
    t.scrollIntoView({block: 'center', behavior: 'instant'});
    const r = t.getBoundingClientRect();
    const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    if (top && /^(IMG|VIDEO|CANVAS|PICTURE)$/.test(top.tagName) && !t.contains(top))
      covered.push({tag: t.tagName.toLowerCase(), text: text.slice(0, 60),
                    by: (top.currentSrc || top.src || top.tagName).split('?')[0].split('/').pop()});
  }
  window.scrollTo(0, 0);
  return {images, headings, covered};
}"""


# The share of elements that are hidden or offset at load THROUGH any ancestor.
# The scout's probe counts an element only if it is staged itself: supabase
# stages every element (77%), while an agent staging each block as one
# `motion.div` reached 10% on twenty-crm-2 with every section below the fold
# entering on arrival. Same page behaviour, a fifth of the score.
_REACH = """() => {
  const all = [...document.querySelectorAll('body *')];
  const staged = new Set();
  for (const el of all) {
    const cs = getComputedStyle(el);
    const m = (cs.transform || '').match(/matrix(3d)?\\(([^)]*)\\)/);
    const v = m ? m[2].split(',').map(Number) : [];
    const dy = m ? (m[1] ? v[13] : v[5]) || 0 : 0;
    if (+cs.opacity < 0.99 || Math.abs(dy) > 1.5) staged.add(el);
  }
  const reached = all.filter(el => {
    for (let x = el; x && x !== document.body; x = x.parentElement) if (staged.has(x)) return true;
    return false;
  }).length;
  return all.length ? Math.round(reached / all.length * 100) / 100 : 0;
}"""


def measure(export: Path, base: str, route: str = "/") -> dict:
    """{images: [{src, natural, box, visible}], headings: [{tag, size, text}],
    covered: [{tag, text, by}], arrival: {share, from, travel, ms}}.

    `arrival` is the scout's own probe (`scout._probe_arrival`), so the built
    page and the sources are measured the same way: read at load, before any
    scrolling, for a reader who has not asked for reduced motion.
    """
    if room.name():
        return json.loads(room.browser_job("measure", str(export), base, route))
    from playwright.sync_api import sync_playwright

    from sparrow.browser import launch

    from sparrow.scout import _probe_arrival

    with sync_playwright() as p:
        browser = launch(p)
        try:
            page = browser.new_page(viewport={"width": WIDTH, "height": 900})
            page.route("**/*", _server(export, base))
            page.goto(HOST + base + route, wait_until="load")
            page.wait_for_timeout(600)
            arrival = {**_probe_arrival(page), "reach": page.evaluate(_REACH)}
            _walk(page)
            return {**page.evaluate(_MEASURE), "arrival": arrival}
        finally:
            browser.close()


def still(export: Path, base: str) -> bytes:
    """The first screen of the home page as a small JPEG, for the console's card."""
    if room.name():
        return room.browser_job("still", str(export), base)
    from playwright.sync_api import sync_playwright

    from sparrow.browser import launch

    with sync_playwright() as p:
        browser = launch(p)
        try:
            page = browser.new_page(viewport={"width": WIDTH, "height": 900},
                                    reduced_motion="reduce")
            page.route("**/*", _server(export, base))
            # The poster stands in. One old 40 MB clip made this take 28 seconds.
            page.route(re.compile(r"\.(mp4|webm|mov)(\?|$)"), lambda r: r.abort())
            page.goto(HOST + base + "/", wait_until="load")
            page.wait_for_timeout(600)      # entrances; nothing below is seen
            return base64.b64decode(_jpeg(page.screenshot()))
        finally:
            browser.close()


def shoot(export: Path, base: str, routes: list[str]) -> list[dict]:
    """[{route, part, of, data}] — base64 JPEGs, top to bottom per route."""
    if room.name():
        return json.loads(room.browser_job("shoot", str(export), base, json.dumps(routes)))
    from playwright.sync_api import sync_playwright

    from sparrow.browser import launch

    serve = _server(export, base)
    shots: list[dict] = []
    with sync_playwright() as p:
        browser = launch(p)
        try:
            page = browser.new_page(viewport={"width": WIDTH, "height": 900},
                                    reduced_motion="reduce")
            page.route("**/*", serve)
            for r in routes:
                page.goto(HOST + base + r, wait_until="load")
                _walk(page)
                height = page.evaluate("document.documentElement.scrollHeight")
                # Taller tiles on a long page, so four always reach the footer.
                tile = max(TILE, -(-height // MAX_TILES))
                tiles = max(1, -(-height // tile))
                for i in range(tiles):
                    png = page.screenshot(full_page=True, clip={
                        "x": 0, "y": i * tile, "width": WIDTH,
                        "height": min(tile, height - i * tile)})
                    shots.append({"route": r, "part": i + 1, "of": tiles, "data": _jpeg(png)})
        finally:
            browser.close()
    return shots


if __name__ == "__main__":      # one job, as another user: `room.browser_job`
    _job, _export, _base, *_rest = sys.argv[1:]
    if _job == "still":
        sys.stdout.buffer.write(still(Path(_export), _base))
    elif _job == "measure":
        print(json.dumps(measure(Path(_export), _base, _rest[0])))
    else:
        print(json.dumps(shoot(Path(_export), _base, json.loads(_rest[0]))))

"""Browser capture for `inspector`.

SCROLL BEFORE YOU SHOOT. Entrance animations bound to `whileInView` start at
opacity 0 and never fire under a plain full-page screenshot, because a full-page
screenshot does not scroll. In experiments/drift-test-01 the first capture pass
reported three of five sections as blank. An inspector shipped without this
would spend the entire retry budget "fixing" sections that were already correct.
"""

from __future__ import annotations

import contextlib
import http.server
import socketserver
import threading
from dataclasses import dataclass, field
from pathlib import Path

from playwright.sync_api import sync_playwright

from sparrow.browser import launch

BREAKPOINTS: dict[str, tuple[int, int]] = {
    "desktop": (1440, 900),
    "tablet": (834, 1112),
    "mobile": (390, 844),
}

# Half a viewport at a time, with a dwell long enough for a 400ms entrance to
# start and an IntersectionObserver to fire.
_SCROLL = """
async () => {
  const step = window.innerHeight / 2;
  for (let y = 0; y < document.body.scrollHeight; y += step) {
    window.scrollTo(0, y);
    await new Promise(r => setTimeout(r, 120));
  }
  window.scrollTo(0, 0);
  await new Promise(r => setTimeout(r, 300));
}
"""


@dataclass
class Shot:
    breakpoint: str
    path: Path
    hidden_elements: list[str]


@dataclass
class SectionShot:
    """One section, at one breakpoint.

    Per-section rather than full-page, for a reason that is arithmetic rather
    than taste. Image tokens are (w*h)/750 after a resize to 1568px on the long
    edge, so a 1440x8690 full-page capture is squashed to roughly 260px wide —
    543 tokens of unreadable postage stamp. A single 1440x900 section is 1,728
    tokens and legible. Per-section also lets a defect name the section it is in.
    """

    section_index: int
    breakpoint: str
    path: Path
    width: int
    height: int
    # The section's own id attribute. Screenshots skip sections under 40px, so
    # the n-th SHOT is not the n-th section: mananshooter-ow's 36px nav was
    # skipped and every verdict landed one section late — the hero's picture
    # judged as "the nav", the footer's as "the feature grid".
    dom_id: str = ""

    @property
    def image_tokens(self) -> int:
        scale = min(1.0, 1568 / max(self.width, self.height))
        return int((self.width * scale) * (self.height * scale) / 750)

    def b64(self) -> str:
        import base64
        return base64.b64encode(self.path.read_bytes()).decode()


@dataclass
class PageReport:
    """Everything deterministic, gathered before any model is asked anything."""

    console_errors: list[str]
    failed_requests: list[str]
    horizontal_overflow: list[str]
    fold_fade: list[str]
    spill: list[str]
    jammed_headings: list[str]
    contrast_failures: list[str]
    sections: list[SectionShot]
    # Per top-level section, in page order: {index, height, words, elements,
    # words_per_k, elements_per_k} — the same measurement the scout takes of a
    # source band, taken of the built page, so the two can be compared.
    density: list[dict] = field(default_factory=list)
    # Per large <canvas> on the built page: {index (section), w, h, coverage,
    # hues, contrast} — the same measurement the scout takes of a source's
    # canvas, so the built one can be held to the sources' span.
    canvases: list[dict] = field(default_factory=list)
    # Section indexes whose h1 is hidden (sr-only, opacity 0, transparent
    # fill) while NO canvas covers its box — measured the way the scout
    # measures `heading_drawn` on a source, inverted. A hidden h1 that a canvas
    # draws is a technique; a hidden h1 nothing draws is a missing headline.
    hidden_undrawn_h1: list[int] = field(default_factory=list)
    # Per section, an image shown more than once in it: {index, name, count}.
    # Measured on the rendered page because the code cannot show it —
    # mananshooter's showcase had ONE <Image> inside a .map(), and it rendered
    # the same three-panel picture in all three cards.
    repeated_images: list[dict] = field(default_factory=list)
    # Per section, where its h1 starts when it starts BELOW the first viewport:
    # {index, top, fold}. Measured on mananshooter-ow: the hero grew to 2,640px
    # with three stacked images above its headline, a reader's first screen
    # was pictures with no words, and the visual pass called the hero clean.
    h1_below_fold: list[dict] = field(default_factory=list)


def base_path(directory: Path) -> str:
    """The path prefix this export was built for, read out of the export itself.

    Previews are built with Next's `basePath` so they work under
    /projects/{id}/preview. That makes every asset URL in the HTML absolute and
    prefixed. Serving the directory at "/" then 404s all of them: measured on a
    real export, 24 failed requests, no stylesheet, no JS, Times New Roman, and
    Motion sections frozen at their initial opacity. The inspector dutifully
    reports the collisions and faded text it sees, the fixer reads the source,
    finds nothing wrong, and disputes. The loop cannot converge because the two
    of them are looking at different pages.

    So ask the HTML where it expects to live rather than assuming root.
    """
    index = directory / "index.html"
    if not index.is_file():
        return ""
    for line in index.read_text(errors="ignore").split('"'):
        marker = line.find("/_next/")
        if marker > 0:
            return line[:marker]
    return ""


@contextlib.contextmanager
def serve(directory: Path, port: int = 4321):
    """Serve a static export at the path it was built for, for one capture run."""
    mount = base_path(directory)

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(directory), **kw)

        def translate_path(self, path):
            if mount and path.startswith(mount):
                path = path[len(mount):] or "/"
            return super().translate_path(path)

        def log_message(self, *a):  # silence
            pass

    class Server(socketserver.TCPServer):
        # Verify runs three rounds back to back on the same port. Without this
        # the second bind lands on a socket still in TIME_WAIT and the round
        # dies with EADDRINUSE partway through a paid run.
        allow_reuse_address = True

    with Server(("", port), Handler) as httpd:
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            yield f"http://localhost:{port}{mount}/"
        finally:
            httpd.shutdown()


def thumbnail(export: Path, dest: Path, width: int = 1440,
              height: int = 900, scale: float = 0.5, port: int = 4733) -> Path:
    """One above-the-fold still of a built export, for the console's cards.

    Deliberately NOT `full_page`: a card is a 16:10 crop of the top of the
    page, and shooting the whole scroll height produces a 12000px image that
    is then thrown away by the CSS. Scrolls first for the same reason
    `capture` does — `whileInView` sections start at opacity 0 — then returns
    to the top before shooting.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    with serve(export, port=port) as url:
        with sync_playwright() as pw:
            browser = launch(pw)
            page = browser.new_page(
                viewport={"width": width, "height": height},
                device_scale_factor=scale,
            )
            page.goto(url, wait_until="load")
            with contextlib.suppress(Exception):
                page.wait_for_load_state("networkidle", timeout=8000)
            with contextlib.suppress(Exception):
                page.evaluate(_SCROLL)
            page.wait_for_timeout(300)
            page.screenshot(path=str(dest))
            browser.close()
    return dest


def capture(
    url: str,
    out_dir: Path,
    *,
    breakpoints: list[str] | None = None,
    scale: int = 2,
) -> list[Shot]:
    out_dir.mkdir(parents=True, exist_ok=True)
    names = breakpoints or list(BREAKPOINTS)
    shots: list[Shot] = []

    with sync_playwright() as pw:
        browser = launch(pw)
        for name in names:
            w, h = BREAKPOINTS[name]
            page = browser.new_page(
                viewport={"width": w, "height": h}, device_scale_factor=scale
            )
            page.goto(url, wait_until="domcontentloaded")
            # Sample BEFORE anything settles — this is what a visitor sees first.
            page.wait_for_timeout(150)
            fold_fade = page.evaluate(_FOLD_FADE)
            page.wait_for_load_state("networkidle")
            page.evaluate(_SCROLL)
            page.wait_for_timeout(600)

            hidden = page.evaluate(_INVISIBLE)

            path = out_dir / f"{name}-full.png"
            page.screenshot(path=str(path), full_page=True)
            shots.append(Shot(name, path, hidden))
            page.close()
        browser.close()
    return shots


_CONTRAST = r"""
() => {
  // Do NOT parse the computed colour string. Chrome returns whatever space the
  // author wrote in — Tailwind v4 tokens are oklch, which computes to
  // `lab(37.49 -32.00 16.52)`. Read as rgb() that is near-black, and every
  // ratio comes out around 1.4:1. Painting to a canvas makes the browser do the
  // conversion, and works for any colour syntax it can parse.
  const px = (() => {
    const c = document.createElement('canvas');
    c.width = c.height = 1;
    const ctx = c.getContext('2d', { willReadFrequently: true });
    return (colour, under) => {
      ctx.clearRect(0, 0, 1, 1);
      ctx.fillStyle = under || '#ffffff';
      ctx.fillRect(0, 0, 1, 1);
      ctx.fillStyle = colour;              // composited over `under`
      ctx.fillRect(0, 0, 1, 1);
      const d = ctx.getImageData(0, 0, 1, 1).data;
      return [d[0], d[1], d[2]];
    };
  })();

  const lum = ([r, g, b]) => {
    const f = (v) => {
      v /= 255;
      return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
  };

  // Composite every ancestor background down to an opaque colour.
  const groundOf = (el) => {
    const stack = [];
    for (let n = el; n; n = n.parentElement) {
      const bg = getComputedStyle(n).backgroundColor;
      if (bg && bg !== 'transparent' && !/rgba\(0, 0, 0, 0\)/.test(bg)) stack.push(bg);
    }
    let rgb = [255, 255, 255];
    for (const bg of stack.reverse()) {
      rgb = px(bg, `rgb(${rgb.join(',')})`);
    }
    return rgb;
  };

  const out = [];
  for (const el of document.querySelectorAll('p,h1,h2,h3,h4,span,a,li,button,td')) {
    const t = (el.textContent || '').trim();
    if (!t || el.children.length) continue;
    const cs = getComputedStyle(el);
    if (parseFloat(cs.opacity) < 0.1 || cs.visibility === 'hidden') continue;
    const size = parseFloat(cs.fontSize);
    const weight = parseInt(cs.fontWeight) || 400;
    const need = (size >= 24 || (size >= 18.66 && weight >= 700)) ? 3.0 : 4.5;
    try {
      const ground = groundOf(el);
      const fg = px(cs.color, `rgb(${ground.join(',')})`);
      const a = lum(fg), b = lum(ground);
      const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      if (ratio < need) {
        out.push(`${ratio.toFixed(2)}:1 (needs ${need}) — "${t.slice(0, 45)}"`);
      }
    } catch {}
  }
  return [...new Set(out)].slice(0, 15);
}
"""

# Document-level scrollWidth is NOT enough. Content can blow past the viewport
# and simply be clipped — by overflow:hidden on an ancestor, or by the viewport
# itself — leaving the page unscrollable but the content cut off. In
# drift-test-02 the mobile hero had both buttons and the entire product panel
# running off-screen while this check reported clean; only the vision pass saw
# it. So walk the box model instead, and report the OUTERMOST offender.
# Only opacity at or near ZERO is a defect. A threshold of 0.9 flagged seven
# elements that were deliberately dimmed to 0.80 and 0.96 alongside ten that were
# genuinely invisible — the noise buries the signal.
# Text above the fold that starts transparent and fades in leaves the first thing
# a visitor sees unreadable for the first few hundred milliseconds. Measured on a
# real build: 6 elements at exactly opacity 0 at first paint, settling only after
# ~1.2s. Every capture in this harness waits 2.5s, so it had never been seen.
#
# The sources do carry faint elements above the fold — 48 on kiro.dev — but their
# counts do not change between 150ms and 2s: that is deliberate dimming, not a
# reveal. The defect is text that is transparent AT FIRST PAINT.
_FOLD_FADE = r"""
() => [...document.querySelectorAll('main *')]
  .filter(e => {
    const r = e.getBoundingClientRect();
    if (r.top > innerHeight || r.height < 8) return false;
    if (!(e.textContent || '').trim() || e.children.length) return false;
    return parseFloat(getComputedStyle(e).opacity) < 0.5;
  })
  .map(e => {
    const t = (e.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 44);
    return `opacity ${getComputedStyle(e).opacity} at first paint — "${t}"`;
  })
  .slice(0, 8)
"""

# Content wider than the box that holds it. Distinct from viewport overflow,
# which only catches things pushing past the page edge: a 45px grid cell holding
# Headlines whose words have run together.
#
# Splitting a headline to animate it word by word wraps each word in an
# `inline-block`, and an inline-block COLLAPSES ITS TRAILING WHITESPACE — so a
# separator written as a plain `" "` is removed by the browser and the headline
# ships as `Buildopen worldswithout compromise.` It survived two full builds and
# a visual judge that reported no finding either time, because a screenshot of
# jammed type still looks like type.
#
# Detected structurally rather than by reading the words: if a heading is built
# from N element children and its rendered text contains fewer than N-1 spaces,
# separators have been swallowed. That is true regardless of language and needs
# no dictionary.
# What each built section carries per 1000px of its height — words and visible
# elements — measured exactly as the scout measures a source band, so a section
# that says half as much over the same height is a number, not an impression.
_DENSITY = r"""
() => {
  const out = [];
  const secs = [...document.querySelectorAll('main > section, main > div > section')];
  secs.forEach((el, i) => {
    const r = el.getBoundingClientRect();
    const h = Math.round(r.height);
    if (h < 40) return;
    const text = (el.innerText || '').replace(/\s+/g, ' ').trim();
    const words = text.split(' ').filter(Boolean).length;
    let elements = 0;
    for (const c of el.querySelectorAll('*')) {
      const b = c.getBoundingClientRect();
      if (b.width < 24 || b.height < 12) continue;
      const own = [...c.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
      if (own || /^(IMG|SVG|VIDEO|CANVAS|BUTTON|INPUT)$/.test(c.tagName)) elements++;
    }
    const perK = (v) => +((v * 1000) / h).toFixed(1);
    out.push({index: i, height: h, words, elements,
              words_per_k: perK(words), elements_per_k: perK(elements)});
  });
  return out;
}
"""

_HIDDEN_H1 = r"""
() => {
  const out = [];
  const secs = [...document.querySelectorAll('main > section, main > div > section')];
  secs.forEach((sec, i) => {
    const h = sec.querySelector('h1');
    if (!h) return;
    const cs = getComputedStyle(h); const q = h.getBoundingClientRect();
    const fill = cs.webkitTextFillColor || cs.color;
    const hidden = parseFloat(cs.opacity) < 0.05 || cs.visibility === 'hidden'
      || /rgba\(\d+, \d+, \d+, 0\)|transparent/.test(fill) || q.width < 2 || q.height < 2
      || (cs.position === 'absolute' && q.width <= 1);
    if (!hidden) return;
    const drawn = [...document.querySelectorAll('canvas')].some(c => {
      const r = c.getBoundingClientRect();
      if (r.width < 240 || r.height < 160) return false;
      const ov = Math.max(0, Math.min(q.right, r.right) - Math.max(q.left, r.left))
               * Math.max(0, Math.min(q.bottom, r.bottom) - Math.max(q.top, r.top));
      return q.width > 1 && ov / (q.width * q.height) >= 0.8;
    });
    if (!drawn) out.push(i);
  });
  return out;
}
"""

_JAMMED = r"""
() => {
  const out = [];
  for (const h of document.querySelectorAll('h1,h2,h3')) {
    const kids = [...h.children].filter(c => (c.innerText || '').trim().length);
    if (kids.length < 2) continue;
    const text = (h.innerText || '').replace(/\s+/g, ' ').trim();
    // A non-breaking space counts: it is the correct separator.
    const gaps = (text.match(/[ \u00A0]/g) || []).length;
    if (gaps < kids.length - 1) {
      out.push(`"${text.slice(0, 60)}" — ${kids.length} animated parts but only `
               + `${gaps} space(s); the separators were collapsed`);
    }
  }
  return out;
}
"""

# 116px of text spills over its neighbour without the document ever scrolling.
# Observed on a real build — "change/retry-policy" and "docs/specs/**" painting
# outside their cells — and invisible to every check in the harness, which is why
# three rounds of fixing never touched it.
#
# scrollWidth vs clientWidth catches it whether the parent clips or not: if it
# clips, the text is silently truncated; if it does not, the text spills.
_H1_FOLD = r"""
(() => {
  const out = [];
  const secs = [...document.querySelectorAll('main > section, main > div > section')];
  secs.forEach((sec, i) => {
    const h = sec.querySelector('h1');
    if (!h) return;
    const top = Math.round(h.getBoundingClientRect().top + window.scrollY);
    if (top > window.innerHeight) out.push({index: i, top, fold: window.innerHeight});
  });
  return out;
})()
"""

_REPEATED = r"""
(() => {
  const out = [];
  const secs = [...document.querySelectorAll('main > section, main > div > section')];
  secs.forEach((sec, i) => {
    const seen = {};
    for (const im of sec.querySelectorAll('img')) {
      const r = im.getBoundingClientRect();
      if (r.width < 60 || r.height < 60) continue;
      const src = (im.currentSrc || im.src || '').split('?')[0].split('/').pop();
      // One asset in several crops is still one picture: hero-1--card.png.
      const key = src.replace(/--[a-z]+(?=\.)/, '').replace(/\.[a-z0-9]+$/, '');
      if (key) seen[key] = (seen[key] || 0) + 1;
    }
    for (const [name, count] of Object.entries(seen))
      if (count > 1) out.push({index: i, name, count});
  });
  return out;
})()
"""

_SPILL = r"""
() => [...document.querySelectorAll('main *')]
  .filter(e => {
    if (e.children.length) return false;
    const t = (e.textContent || '').trim();
    if (!t) return false;
    const r = e.getBoundingClientRect();
    if (r.width < 8 || r.height < 6) return false;
    return e.scrollWidth - e.clientWidth > 8;
  })
  .map(e => {
    const t = (e.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 40);
    const over = e.scrollWidth - e.clientWidth;
    const clipped = /hidden|clip/.test(getComputedStyle(e.parentElement).overflow);
    return `"${t}" needs ${e.scrollWidth}px in a ${e.clientWidth}px box `
         + `(${over}px ${clipped ? 'truncated' : 'spilling outside it'})`;
  })
  .slice(0, 10)
"""

_UNSTICK = r"""
() => {
  for (const el of document.querySelectorAll('body *')) {
    const p = getComputedStyle(el).position;
    if (p === 'sticky' || p === 'fixed') {
      el.style.setProperty('position', 'static', 'important');
      el.style.setProperty('top', 'auto', 'important');
    }
  }
}
"""

_INVISIBLE = r"""
() => [...document.querySelectorAll('section, section *')]
  .filter(e => parseFloat(getComputedStyle(e).opacity) <= 0.05)
  .map(e => {
    const r = e.getBoundingClientRect();
    const t = (e.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 40);
    return `<${e.tagName.toLowerCase()}> y=${Math.round(r.top + scrollY)} "${t}"`;
  })
  .slice(0, 20)
"""

_OVERFLOW = r"""
() => {
  const vw = document.documentElement.clientWidth;
  const bad = new Set();
  for (const el of document.querySelectorAll('main, main *')) {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) continue;
    if (r.right > vw + 1 || r.left < -1) bad.add(el);
  }
  const out = [];
  for (const el of bad) {
    // Only the outermost element of an overflowing subtree is the real defect.
    let p = el.parentElement, nested = false;
    while (p) { if (bad.has(p)) { nested = true; break; } p = p.parentElement; }
    if (nested) continue;
    const r = el.getBoundingClientRect();
    const t = (el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 40);
    out.push(
      `<${el.tagName.toLowerCase()}> spans ${Math.round(r.left)}px..${Math.round(r.right)}px ` +
      `in a ${vw}px viewport` + (t ? ` — "${t}"` : '')
    );
  }
  return out.slice(0, 8);
}
"""


def inspect_page(
    url: str,
    out_dir: Path,
    *,
    breakpoints: list[str] | None = None,
    scale: int = 2,
) -> dict[str, PageReport]:
    """Deterministic pass. No model is involved anywhere in this function.

    Everything a regex, a DOM query or arithmetic can answer is answered here,
    because a violation a computer can find is not worth a vision call.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    reports: dict[str, PageReport] = {}

    with sync_playwright() as pw:
        browser = launch(pw)
        for name in breakpoints or ["desktop", "mobile"]:
            w, h = BREAKPOINTS[name]
            page = browser.new_page(
                viewport={"width": w, "height": h}, device_scale_factor=scale
            )
            errors: list[str] = []
            failed: list[str] = []
            page.on("console", lambda m: errors.append(m.text[:200])
                    if m.type == "error" else None)
            # GET only. A HEAD that fails is not a missing asset — nothing on
            # the page is rendered from one — and a stray `HEAD .../preview/`
            # was enough to make the verify guard refuse to inspect a page whose
            # every stylesheet, script and image had loaded fine.
            page.on("requestfailed",
                    lambda r: failed.append(f"{r.method} {r.url[:110]}")
                    if r.method == "GET" else None)
            # AND the 4xx/5xx responses, which `requestfailed` does NOT report.
            # Playwright fires `requestfailed` only for network-level failures —
            # DNS, refused, aborted. A 404 is a perfectly successful response
            # carrying a 4xx status, so an <img> pointing at a file that was
            # never generated fires nothing at all.
            #
            # Measured on meridian-v2: the builder was given ten assets and wrote
            # markup for fifteen, so product-showcase-2/3/4 and testimonial-2/3
            # 404'd on every load. This guard exists precisely to stop the run
            # inspecting a page whose imagery is missing, and it watched five
            # holes go past because it was listening to the wrong event.
            page.on("response",
                    lambda r: failed.append(f"{r.status} {r.url[:110]}")
                    if r.status >= 400 and r.request.method == "GET" else None)

            page.goto(url, wait_until="domcontentloaded")
            # Sample BEFORE anything settles — this is what a visitor sees first.
            page.wait_for_timeout(150)
            fold_fade = page.evaluate(_FOLD_FADE)
            page.wait_for_load_state("networkidle")
            page.evaluate(_SCROLL)
            page.wait_for_timeout(600)

            # Playwright scrolls an element to the top of the viewport before
            # capturing it, so a sticky header lands on top of whatever is being
            # captured. Every section then looks like it has a nav bar over its
            # first line. Neutralise sticky/fixed for the duration so the
            # inspector sees the section, not the chrome.
            page.add_style_tag(content=(
                "[data-sparrow-unstick]{position:static!important;top:auto!important}"
            ))
            page.evaluate("""() => {
              for (const el of document.querySelectorAll('body *')) {
                const p = getComputedStyle(el).position;
                if (p === 'sticky' || p === 'fixed') el.setAttribute('data-sparrow-unstick', '');
              }
            }""")

            canvases: list[dict] = []
            if name == "desktop":
                from sparrow.scout import _canvas_weight_avg
                secs = page.query_selector_all("main > section, main > div > section")
                for i, sec in enumerate(secs):
                    for c in sec.query_selector_all("canvas")[:2]:
                        try:
                            box = c.bounding_box()
                            if not box or box["width"] < 240 or box["height"] < 160:
                                continue
                            c.scroll_into_view_if_needed(timeout=3000)
                            page.wait_for_timeout(700)
                            frames = []
                            for k in range(3):
                                cp = out_dir / f"{name}-s{i:02d}-canvas{k}.png"
                                c.screenshot(path=str(cp), timeout=8000)
                                frames.append(cp)
                                page.wait_for_timeout(900)
                            canvases.append({"index": i, "w": int(box["width"]),
                                             "h": int(box["height"]), **_canvas_weight_avg(frames)})
                        except Exception:
                            pass

            shots: list[SectionShot] = []
            for i, el in enumerate(page.query_selector_all("main > section, main > div > section")):
                box = el.bounding_box()
                if not box or box["height"] < 40:
                    continue
                path = out_dir / f"{name}-s{i:02d}.png"
                el.screenshot(path=str(path))
                shots.append(SectionShot(
                    i, name, path, int(box["width"]), int(box["height"]),
                    dom_id=el.get_attribute("id") or "",
                ))

            reports[name] = PageReport(
                console_errors=sorted(set(errors))[:10],
                failed_requests=sorted(set(failed))[:10],
                horizontal_overflow=page.evaluate(_OVERFLOW),
                fold_fade=fold_fade,
                spill=page.evaluate(_SPILL),
                jammed_headings=page.evaluate(_JAMMED),
                contrast_failures=page.evaluate(_CONTRAST),
                sections=shots,
                density=page.evaluate(_DENSITY) if name == "desktop" else [],
                canvases=canvases,
                hidden_undrawn_h1=page.evaluate(_HIDDEN_H1) if name == "desktop" else [],
                repeated_images=page.evaluate(_REPEATED) if name == "desktop" else [],
                h1_below_fold=page.evaluate(_H1_FOLD) if name == "desktop" else [],
            )
            page.close()
        browser.close()
    return reports

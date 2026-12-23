/**
 * Runs inside every previewed site, added by the console's server as it serves
 * the page (src/lib/preview-host.ts) — it is never part of the site itself.
 *
 * The preview is on another origin, so the console can no longer reach into it.
 * This is the other half of the conversation: it says which page is showing,
 * goes back when asked, and runs Select — a highlight follows the pointer, a
 * click is captured before the site sees it, and the element is described.
 *
 * The console treats everything sent from here as untrusted
 * (src/lib/preview-bridge.ts): the site's own code could send the same messages.
 * Plain JavaScript because it is served as it is, not bundled.
 */
(() => {
  if (window.parent === window) return; // opened in a tab of its own

  const BASE = /^\/projects\/[^/]+\/preview/;
  // Inline pieces (a line-wrapping <span> inside a heading, an icon's <path>)
  // are not what an owner means by "this": promote them to the nearest element
  // that is — the heading, paragraph, button, link or image they belong to.
  const MEANINGFUL =
    "h1,h2,h3,h4,h5,h6,p,a,button,li,img,video,figure,blockquote,label,input,textarea,select,table";
  const INLINE = new Set(
    "SPAN STRONG EM B I SMALL BR SUP SUB MARK path svg g use circle rect line polyline".split(" ")
  );

  // Any parent: only the console may frame this page (frame-ancestors), and
  // nothing sent is a secret from whoever can already see the page.
  const send = (message) => window.parent.postMessage({ sparrow: 1, ...message }, "*");
  const page = () => location.pathname.replace(BASE, "") || "/";
  const squash = (s) => (s || "").replace(/\s+/g, " ").trim();

  function meaningful(el) {
    if (!INLINE.has(el.tagName)) return el;
    return el.closest(MEANINGFUL) ?? el.closest("div,section,header,footer,nav,article") ?? el;
  }

  function describe(el) {
    const tag = el.tagName.toLowerCase();
    const text = squash(el.innerText || el.textContent);
    const alt = el.getAttribute("alt") || el.getAttribute("aria-label") || "";
    // The block: the ancestor that is a direct child of <main> (or <body>) —
    // the section the generator built as one component.
    let block = el;
    while (block.parentElement && !["MAIN", "BODY"].includes(block.parentElement.tagName)) {
      block = block.parentElement;
    }
    let blockDesc = "the page";
    if (block.parentElement) {
      const siblings = Array.from(block.parentElement.children);
      const heading = squash(block.querySelector("h1, h2, h3")?.textContent);
      blockDesc = `block ${siblings.indexOf(block) + 1} of ${siblings.length} on the page (a <${block.tagName.toLowerCase()}>${
        heading ? ` whose heading reads "${heading.slice(0, 90)}"` : ""
      })`;
    }
    const file = tag === "img" ? el.getAttribute("src")?.split("/").pop() : "";
    const shown = (text || alt || file || "").slice(0, 60);
    return {
      page: page(),
      tag,
      text: text.slice(0, 400),
      label: shown ? `${tag} · ${shown}` : tag,
      block: blockDesc,
      html: el.outerHTML.replace(/\s+/g, " ").slice(0, 1200),
    };
  }

  // ── Select ──────────────────────────────────────────────────────────────
  let stop = null;

  function start() {
    const hl = document.createElement("div");
    const tag = document.createElement("div");
    hl.style.cssText =
      "position:fixed;pointer-events:none;z-index:2147483647;border:2px solid #818cf8;" +
      "background:rgba(129,140,248,.10);border-radius:4px;transition:all 60ms ease-out;display:none";
    tag.style.cssText =
      "position:absolute;left:-2px;top:-22px;background:#818cf8;color:#fff;font:600 11px ui-monospace,monospace;" +
      "padding:2px 6px;border-radius:4px 4px 4px 0;white-space:nowrap";
    hl.appendChild(tag);
    document.body.appendChild(hl);
    const cursor = document.body.style.cursor;
    document.body.style.cursor = "crosshair";

    const pick = (e) => {
      const el = e.target instanceof Element ? meaningful(e.target) : null;
      return !el || el === document.body || el === document.documentElement ? null : el;
    };
    const move = (e) => {
      const el = pick(e);
      if (!el) {
        hl.style.display = "none";
        return;
      }
      const r = el.getBoundingClientRect();
      Object.assign(hl.style, {
        display: "block",
        left: `${r.left}px`,
        top: `${r.top}px`,
        width: `${r.width}px`,
        height: `${r.height}px`,
      });
      tag.textContent = el.tagName.toLowerCase();
      tag.style.top = r.top < 24 ? "100%" : "-22px";
    };
    const swallow = (e) => {
      e.preventDefault();
      e.stopPropagation();
    };
    const click = (e) => {
      swallow(e);
      const el = pick(e);
      if (el) send({ type: "picked", element: describe(el) });
    };
    const key = (e) => {
      if (e.key === "Escape") send({ type: "cancel" });
    };
    // On window, capturing: ahead of any listener the site put on document.
    const on = [
      ["mousemove", move],
      ["click", click],
      ["mousedown", swallow],
      ["keydown", key],
    ];
    on.forEach(([type, fn]) => window.addEventListener(type, fn, true));
    stop = () => {
      on.forEach(([type, fn]) => window.removeEventListener(type, fn, true));
      hl.remove();
      document.body.style.cursor = cursor;
      stop = null;
    };
  }

  window.addEventListener("message", (e) => {
    if (e.source !== window.parent || e.data?.sparrow !== 1) return;
    if (e.data.type === "select") {
      if (e.data.on && !stop) start();
      if (!e.data.on) stop?.();
    }
    if (e.data.type === "back") history.back();
  });

  // ── which page is showing ───────────────────────────────────────────────
  // A link inside the site usually changes the page without loading a new
  // document, so the address is watched as well as announced.
  let said = null;
  const announce = () => {
    if (page() === said) return;
    said = page();
    send({ type: "page", path: said });
  };
  for (const name of ["pushState", "replaceState"]) {
    const original = history[name];
    history[name] = function (...args) {
      const out = original.apply(this, args);
      announce();
      return out;
    };
  }
  window.addEventListener("popstate", announce);
  // Back from the browser's page cache: the document is old, the console's
  // idea of the page is not.
  window.addEventListener("pageshow", () => {
    said = null;
    announce();
  });
  if (document.readyState !== "loading") announce();
  else document.addEventListener("DOMContentLoaded", announce);
})();

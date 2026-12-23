/**
 * The console's half of talking to a previewed site, which is on another
 * origin. The other half is `public/preview-inspector.js`, inside the site.
 *
 * What arrives is UNTRUSTED: the site's own code — written by a model — shares
 * a window with the inspector and can send anything it can. So a message has to
 * come from the frame's window and origin, and every field is checked and cut
 * to size here before a component sees it.
 */

/** An element the owner clicked in the preview, as the chat attaches it. */
export type PickedElement = {
  id: string;
  /** The page it is on, under the site root: "/pricing/". */
  page: string;
  tag: string;
  /** Its visible text, trimmed. */
  text: string;
  /** Short chip label: "h1 · Pricing for customer operations." */
  label: string;
  /** The top-level block of the page it sits in, described for the agent. */
  block: string;
  /** Its own markup, truncated — enough to find it in the source. */
  html: string;
};

export type FromPreview =
  { type: "page"; path: string } | { type: "picked"; element: PickedElement } | { type: "cancel" };

export type ToPreview = { type: "select"; on: boolean } | { type: "back" };

function record(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null ? (value as Record<string, unknown>) : {};
}

function text(value: unknown, max: number): string {
  return typeof value === "string" ? value.slice(0, max) : "";
}

/** A path under the site root, or null: it ends up in the address bar and in
 *  the link that opens the site, so it may only ever be a plain path. */
function sitePath(value: unknown): string | null {
  const path = text(value, 300);
  return /^\/(?!\/)[^\s\\?#]*$/.test(path) ? path : null;
}

/** The message, if the frame sent it and it is one we know; otherwise null. */
export function readPreviewMessage(
  event: Pick<MessageEvent<unknown>, "source" | "origin" | "data">,
  frame: MessageEventSource | null | undefined,
  origin: string | null
): FromPreview | null {
  if (!frame || event.source !== frame || !origin || event.origin !== origin) return null;
  const data = record(event.data);
  if (data.sparrow !== 1) return null;

  if (data.type === "cancel") return { type: "cancel" };
  if (data.type === "page") {
    const path = sitePath(data.path);
    return path ? { type: "page", path } : null;
  }
  if (data.type === "picked") {
    const el = record(data.element);
    const tag = text(el.tag, 40);
    if (!tag) return null;
    return {
      type: "picked",
      element: {
        id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
        page: sitePath(el.page) ?? "/",
        tag,
        text: text(el.text, 400),
        label: text(el.label, 120) || tag,
        block: text(el.block, 240),
        html: text(el.html, 1200),
      },
    };
  }
  return null;
}

export function tellPreview(frame: HTMLIFrameElement | null, origin: string | null, m: ToPreview) {
  if (origin) frame?.contentWindow?.postMessage({ sparrow: 1, ...m }, origin);
}

/** The origin of a preview address from the API, or null if it is not one. */
export function previewOrigin(src: string | undefined): string | null {
  try {
    return src ? new URL(src).origin : null;
  } catch {
    return null;
  }
}

/**
 * Client for the real backend — see backend/API.md and backend/src/sparrow/api.py.
 *
 * A run is not request/response: it takes minutes and stops twice for a human
 * (three gates minus the brief gate, which this flow always clears up front
 * by supplying a brief at creation time). `advance()` starts one leg of the
 * run — from wherever it's paused to the next gate, the end, or a failure —
 * and streams its events; the caller re-invokes it after answering a gate.
 */

/** This origin's forwarding route (src/app/api, src/lib/office.ts). The browser
 *  never calls the office API itself and never holds a token: its session
 *  cookie rides along, and the console's server adds the token. */
const API_URL = "/api";
/** Every API route is versioned. The preview is not: its path is compiled
 *  into each built site, and served on another address (`preview_url`). */
const V1 = `${API_URL}/v1`;

/** `fetch`, plus the one place a lapsed session is handled: a 401 means the
 *  sign-in expired, so the whole page goes to the login screen and comes back
 *  here afterwards. Screens never handle a 401 themselves. */
async function call(input: string, init?: RequestInit): Promise<Response> {
  const res = await fetch(input, init);
  if (res.status === 401 && typeof window !== "undefined") {
    // A full page load, on purpose: /auth/login is Auth0's route, served by
    // the proxy, not a Next page — a client-side router push would never
    // reach it. Absolute, so it cannot be mistaken for an app route.
    const login = new URL("/auth/login", window.location.origin);
    login.searchParams.set("returnTo", `${window.location.pathname}${window.location.search}`);
    window.location.assign(login.toString());
  }
  return res;
}

export type Brief = {
  /** The one fact every section must agree on — without it the builders each
   *  invent a name and the nav disagrees with the footer. Extracted by
   *  /interview, so it has to be forwarded here or it is lost. */
  product_name?: string;
  category: string;
  offering: string;
  audience: string;
  tone: string;
  primary_action: string;
  secondary_action?: string | null;
};

export type InterviewResult = {
  brief: Brief;
  constraints: string[];
  assumed: string[];
  confidence: string;
};

async function asJson<T>(res: Response, what: string): Promise<T> {
  // A limit, or asleep: the reason is written for the person who reads it.
  if (res.status === 429 || res.status === 503) throw await errorDetail(res, what);
  if (!res.ok) {
    const body = await res.text().catch(() => "");
    throw new Error(`${what} failed (${res.status}): ${body.slice(0, 300)}`);
  }
  return res.json();
}

/** The reason from an error response. Every API error is an RFC 9457 problem
 *  whose `detail` is a string; a body that is not JSON (a proxy's HTML error
 *  page) is its own detail. */
async function errorDetail(res: Response, what: string): Promise<Error> {
  const body = await res.text().catch(() => "");
  let detail: unknown = body;
  try {
    detail = JSON.parse(body).detail ?? body;
  } catch {
    // Not JSON: the raw body is the detail.
  }
  return new Error(String(detail).slice(0, 300) || `${what} failed (${res.status})`);
}

export function interview(prompt: string): Promise<InterviewResult> {
  return call(`${V1}/briefs`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ prompt }),
  }).then((r) => asJson(r, "interview"));
}

export function createProject(input: {
  project_id: string;
  brief: Brief;
  constraints: string[];
  urls: string[];
}): Promise<{ project_id: string; stage: string }> {
  return call(`${V1}/projects`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      project_id: input.project_id,
      product_name: input.brief.product_name ?? "",
      category: input.brief.category,
      offering: input.brief.offering,
      audience: input.brief.audience,
      tone: input.brief.tone,
      primary_action: input.brief.primary_action,
      secondary_action: input.brief.secondary_action ?? null,
      constraints: input.constraints,
      urls: input.urls,
    }),
  }).then((r) => asJson(r, "create project"));
}

export type RunEventKind =
  "started" | "progress" | "blocked" | "awaiting" | "done" | "failed" | "stopped";

export type RunEvent = {
  stage: string;
  kind: RunEventKind;
  message: string;
  cost: number;
  data: Record<string, unknown>;
  spent: number;
};

/**
 * Drives one leg of a run: from wherever it's paused to the next gate, the
 * end, or a failure. Starting a run returns its URL; its events are read from
 * that run by id, not from "whatever is running" — a leg can reach its gate
 * before the GET arrives, and by id it still replays in full. If a run was
 * already in flight the server returns that one, so nothing is billed twice.
 */
export async function advance(
  projectId: string,
  onEvent: (e: RunEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  const started = await call(`${V1}/projects/${projectId}/runs`, { method: "POST", signal });
  const run = await asJson<{ links: { events: string } }>(started, "advance");
  const res = await call(`${API_URL}${run.links.events}`, { signal });
  return readEvents(res, "advance", onEvent);
}

/**
 * Attach to a run that is already advancing — started from another tab, from
 * curl, or from this tab before a reload. Replays everything emitted so far,
 * then follows the live tail. Never starts anything: if nothing is running it
 * ends immediately, and the caller should read `getProject` for where the
 * project is parked.
 */
export async function follow(
  projectId: string,
  onEvent: (e: RunEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  const res = await call(`${V1}/projects/${projectId}/runs/current/events`, { signal });
  return readEvents(res, "follow", onEvent);
}

/**
 * Ask the in-flight run to stop. Cooperative: it stops at the run's next
 * event, so a stage is never cut off mid-write, and Resume picks the same
 * stage up again. The stream the caller is reading ends with a "stopped" event.
 */
export async function stopRun(projectId: string): Promise<void> {
  const res = await call(`${V1}/projects/${projectId}/runs/current`, { method: "DELETE" });
  if (!res.ok && res.status !== 409) {
    throw new Error(`stop failed (${res.status})`);
  }
}

async function readEvents<T = RunEvent>(
  res: Response,
  what: string,
  onEvent: (e: T) => void
): Promise<void> {
  if (!res.ok || !res.body) {
    throw new Error(`${what} failed (${res.status})`);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });

    const chunks = buf.split("\n\n");
    buf = chunks.pop() ?? "";

    for (const chunk of chunks) {
      if (chunk.includes("event: end")) continue;
      if (chunk.startsWith(":")) continue; // keepalive comment
      const line = chunk.split("\n").find((l) => l.startsWith("data: "));
      if (!line) continue;
      try {
        onEvent(JSON.parse(line.slice("data: ".length)) as T);
      } catch {
        // A malformed chunk shouldn't kill the stream — skip it.
      }
    }
  }
}

/**
 * One choice at a gate. At gate 2 these are design directions and carry a
 * `specimen` — a rendered PNG of the direction's actual palette and type.
 * The backend renders those precisely because the prose signature ("a
 * perforated remittance-advice ribbon") is not something a business owner
 * can answer; swatches are. Index -1 is the "none of these" escape hatch,
 * which requires a note saying what to change.
 *
 * At the material gate, options split on `kind`:
 * - "image": asset upload/generate/skip decisions
 * - "fact": invented copy that needs confirmation (ask_id, draft, invented)
 */
/** One answer the gate offers for an asset or a fact. */
export type GateChoice = {
  choice: string;
  label: string;
  detail?: string;
  /** Facts only: "text" means this answer takes a typed value. */
  field?: string;
  /** Uploads only: the human-readable list of formats this slot takes. */
  accepts?: string;
  /** Uploads only: where the file goes, with PUT. */
  put_file_to?: string;
};

/** Every kind of thing the material gate can ask about. `logo` and `video`
 *  are asset kinds alongside `image`; each carries its own `choices`, and
 *  they differ — a logo can be a wordmark but never generated, a video is
 *  used untouched if uploaded. Render the choices the server sends rather
 *  than assuming three radios; that assumption is what dropped the logo and
 *  video rows on the floor and left the gate impossible to answer. */
export type AssetKind = "image" | "logo" | "video" | "portrait";

export type GateOption = {
  kind?: AssetKind | "fact" | "product_name";
  /** product_name only: the one-line reason the gate exists. */
  why?: string;
  choice?: string | number;
  label?: string;
  index?: number;
  signature?: string;
  atmosphere?: string;
  type?: string;
  specimen?: string | null;
  // Asset fields
  asset_id?: string;
  brief?: string;
  prominence?: string;
  uploaded?: boolean;
  // Fact question fields
  ask_id?: string;
  section_id?: string;
  slot?: string;
  question?: string;
  draft?: string;
  invented?: string;
  source_example?: string;
  choices?: GateChoice[];
};

/** One row of the asset plan — what the run intends to make or use for a
 *  slot. `decision` is null until the gate is answered. */
export type AssetPlanEntry = {
  id: string;
  section_id: string;
  kind?: AssetKind;
  brief: string;
  prominence: string;
  decision?: "upload" | "generate" | "skip" | "wordmark" | null;
  upload?: string | null;
};

/** The plan, before or after the gate. 404s until the run has one. */
export function getAssetPlan(projectId: string): Promise<AssetPlanEntry[]> {
  return call(`${V1}/projects/${projectId}/assets`)
    .then((r) => (r.ok ? r.json() : []))
    .catch(() => []);
}

/** Where a produced asset can be fetched from, the moment it exists —
 *  before BUILD has written the export that `/preview/` serves from. */
export function producedFileUrl(projectId: string, path: string): string {
  return `${V1}/projects/${projectId}/files/${path}`;
}

/** An asset the run actually produced, as recorded on the blackboard.
 *  `path` is relative to `workspace/public`; see `producedFileUrl`. */
export type BlackboardAsset = {
  id: string;
  section_id: string;
  kind: AssetKind;
  provenance: "generated" | "user_supplied" | string;
  path: string;
  width?: number;
  height?: number;
  brief?: string;
};

export type GateInfo = {
  awaiting: boolean;
  gate?: string;
  question?: string;
  options?: GateOption[];
  artifacts?: string[];
};

/** Absolute URL for a server-relative artifact path the API handed back. */
export function assetUrl(path: string): string {
  return path.startsWith("http") ? path : `${API_URL}${path}`;
}

export function getGate(projectId: string): Promise<GateInfo> {
  return call(`${V1}/projects/${projectId}/gate`).then((r) => asJson(r, "gate"));
}

export type Direction = {
  index: number;
  signature: string;
  atmosphere: string;
  type: string;
  revised: string;
};

export function getDirections(projectId: string): Promise<Direction[]> {
  return call(`${V1}/projects/${projectId}/directions`).then((r) => asJson(r, "directions"));
}

/** One answer to whichever gate is open. Which fields matter depends on the
 *  gate: `product_name` at the brief gate, `choice` (+ `note`) at design and
 *  preview, `assets` + `content` at the material gate. */
export type GateAnswer = {
  choice?: string | number;
  note?: string;
  assets?: Record<string, string>;
  content?: Record<string, string>;
  product_name?: string;
};

export function answerGate(
  projectId: string,
  payload: GateAnswer
): Promise<{ stage: string; decisions?: Record<string, string>; content_answered?: number }> {
  return call(`${V1}/projects/${projectId}/gate/answers`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  }).then((r) => asJson(r, "answer gate"));
}

export function uploadAsset(
  projectId: string,
  assetId: string,
  file: File
): Promise<{ asset_id: string; stored: string; bytes: number }> {
  const formData = new FormData();
  formData.append("file", file);
  return call(`${V1}/projects/${projectId}/assets/${assetId}`, {
    method: "PUT",
    body: formData,
  }).then((r) => asJson(r, "upload asset"));
}

/**
 * A still of the built page, for cards and for the workspace's pre-build
 * poster. Cheap and cached server-side — unlike the preview, which is a
 * whole live site and costs a page load every time it is mounted.
 */
export function thumbUrl(projectId: string, version = 0): string {
  return `${V1}/projects/${projectId}/thumb?v=${version}`;
}

/** One section's capture from the last verify pass. */
export function sectionShotUrl(
  projectId: string,
  index: number,
  device: "desktop" | "mobile" = "desktop"
): string {
  const n = String(index).padStart(2, "0");
  return `${V1}/projects/${projectId}/shots/sections/${device}-s${n}.png`;
}

/** Filesystem-safe, human-readable project id derived from the prompt. */
export function slugify(text: string): string {
  const base = text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 40);
  const suffix = Date.now().toString(36).slice(-5);
  return `${base || "project"}-${suffix}`;
}

/* --------------------------------------------------------------- projects */

/**
 * One row of GET /projects.
 *
 * `project_id` is the directory name and the ONLY id that can be navigated
 * to — the blackboard carries a field of the same name that can disagree
 * with it, and reading that one instead is exactly the bug that sent the UI
 * to the wrong project. Never derive the id from anywhere else.
 *
 * A row with `readable: false` predates a schema change and cannot be
 * parsed, but still carries id, timestamp and preview flag, so it renders as
 * a disabled card rather than taking the whole list down.
 */
export type ProjectSummary = {
  project_id: string;
  readable: boolean;
  reason?: string;
  product_name?: string;
  category?: string;
  stage?: string;
  sections?: number;
  built?: number;
  assets?: number;
  has_preview?: boolean;
  /** The built site, on an address of its own. Good for a day or two: read
   *  it afresh, never store it. */
  preview_url?: string | null;
  /** Its first version is finished and it is edited in the studio now. `stage`
   *  stays wherever the pipeline left it. */
  in_studio?: boolean;
  /** Changes when the site does; goes into `thumbUrl`. */
  thumb_version?: number;
  /** Whether `thumbUrl` can answer without launching a browser first. */
  thumb_ready?: boolean;
  /** A run is executing on the server right now — follow it, don't offer Resume. */
  running?: boolean;
  updated_at?: number;
};

type ProjectPage = { items: ProjectSummary[]; next_cursor: string | null };

/** Every project, newest first as the API sorts them — render in that order.
 *  The API pages; the home screen shows all, so this follows the cursor. The
 *  page cap stops a server that keeps returning a cursor from looping forever. */
export async function listProjects(): Promise<ProjectSummary[]> {
  const all: ProjectSummary[] = [];
  let cursor: string | null = null;
  for (let page = 0; page < 50; page++) {
    const after: string = cursor ? `&cursor=${encodeURIComponent(cursor)}` : "";
    const res = await call(`${V1}/projects?limit=200${after}`);
    const body: ProjectPage = await asJson<ProjectPage>(res, "list projects");
    all.push(...body.items);
    cursor = body.next_cursor;
    if (!cursor) break;
  }
  return all;
}

/**
 * One section of the page, as `compose` left it.
 *
 * This is the plan the builder works from, and it exists on the blackboard
 * well before any of it is built — which is what lets the workspace show the
 * shape of the page while it is still being made, instead of a spinner.
 */
export type Section = {
  id: string;
  order: number;
  blueprint_id: string;
  component_name?: string;
  /** compose's call, not the builder's — see CLAUDE.md §6. */
  ground?: string;
  width?: string;
  archetype?: string;
  archetype_how?: string;
  /** Why this section looks different from its neighbours. Written for a
   *  human, so it can be shown to one. */
  contrast?: string;
  treatments?: { name?: string; where?: string; how?: string }[];
  /** Exactly one section on the page carries it. */
  carries_signature?: boolean;
  carries_motion?: boolean;
  status?: string;
  attempts?: number;
};

export type ProjectDetail = {
  project_id: string;
  stage: string;
  /** True while a run is executing on the server. The console used to ignore
   *  this and show "Stopped" over a run in progress. */
  advancing?: boolean;
  /** Handed to the studio; the pipeline no longer runs on it. */
  in_studio?: boolean;
  /** A built site exists to preview (or the studio holds it). */
  has_preview?: boolean;
  /** The built site, on an address of its own. Good for a day or two: read
   *  it afresh, never store it. */
  preview_url?: string | null;
  spent: number;
  awaiting_gate: string | null;
  blackboard: {
    brief?: Brief | null;
    sections?: Section[];
    assets?: BlackboardAsset[];
  };
  log: { stage: string; kind: string; message: string; cost: number }[];
};

/** The page plan alone — cheap enough to re-read whenever a stage lands. */
export function getSections(projectId: string): Promise<Section[]> {
  return getProject(projectId)
    .then((d) => (d.blackboard?.sections ?? []).slice().sort((a, b) => a.order - b.order))
    .catch(() => []);
}

/** What the run has produced so far — populated by the assets stage. */
export function getMadeAssets(projectId: string): Promise<BlackboardAsset[]> {
  return getProject(projectId)
    .then((d) => d.blackboard?.assets ?? [])
    .catch(() => []);
}

export function getProject(projectId: string): Promise<ProjectDetail> {
  return call(`${V1}/projects/${projectId}`).then((r) => asJson(r, "project"));
}

/** A stage id like "gate:design" means a human is blocking the run. */
export function isWaitingOnHuman(stage?: string): boolean {
  return Boolean(stage?.startsWith("gate:"));
}

export type ProjectStatus = "running" | "done" | "waiting" | "stopped";

/** What a project's card says about it. The stage alone cannot: a site in the
 *  studio is finished whatever stage the pipeline stopped recording at, and
 *  every one of them was shown as "Stopped at verify". */
export function projectStatus(
  p: Pick<ProjectSummary, "running" | "in_studio" | "stage">
): ProjectStatus {
  if (p.running) return "running";
  if (p.in_studio || p.stage === "done") return "done";
  return isWaitingOnHuman(p.stage) ? "waiting" : "stopped";
}

// ── studio ────────────────────────────────────────────────────────────────
// Editing a finished site. The agent runs in the workshop, never in the
// office; the office relays. One request is one "turn": it streams progress
// and ends with `done` (what changed, the agent's plain-language reply) or
// `error`.

export type StudioEvent =
  | { kind: "status"; text: string }
  | { kind: "tool"; id: string; tool: string; target: string; detail: string }
  | { kind: "tool_result"; id: string; ok: boolean; summary: string }
  | { kind: "todos"; items: { content: string; status: "pending" | "in_progress" | "completed" }[] }
  | { kind: "note"; text: string }
  | {
      kind: "done";
      reply: string;
      changed: string[];
      checkpoint: string | null;
      /** The change broke the site and was thrown away; nothing was kept. */
      reverted: boolean;
      seconds: number;
    }
  | { kind: "error"; text: string; stopped?: boolean };

export type StudioSuggestion = {
  label: string;
  prompt: string;
  kind: "page" | "content" | "look" | "motion" | "fix";
};

export type StudioCheckpoint = { id: string; at: number; message: string };

export async function studioTurn(
  projectId: string,
  message: string,
  onEvent: (e: StudioEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  const res = await call(`${V1}/projects/${projectId}/studio/turns`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ message }),
    signal,
  });
  if (!res.ok) throw await errorDetail(res, "studio");
  return readEvents<StudioEvent>(res, "studio", onEvent);
}

/** The owner started writing a request: have the site's container ready by the
 *  time they send it. A hint, so a refusal is nobody's business. */
export async function studioRoom(projectId: string): Promise<void> {
  // Not `call`: signed out, that would leave the page in the middle of a sentence.
  await fetch(`${V1}/projects/${projectId}/studio/room`, { method: "POST" }).catch(() => {});
}

/** What the fast flow held back until the first version existed. Each option
 *  is a material-gate option plus `used`: what the first version did instead
 *  (generate | wordmark | skip | retracted). */
export type Followups = {
  waiting: boolean;
  question: string;
  options: (GateOption & { used?: string })[];
};

export async function getFollowups(projectId: string): Promise<Followups> {
  const res = await call(`${V1}/projects/${projectId}/followups`);
  return asJson<Followups>(res, "follow-ups");
}

/** Apply the owner's material to the first version. Streams like a studio
 *  turn: the agent places every file and fact in one pass and looks once. */
export async function answerFollowups(
  projectId: string,
  payload: GateAnswer,
  onEvent: (e: StudioEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  const res = await call(`${V1}/projects/${projectId}/followups`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ assets: payload.assets ?? {}, content: payload.content ?? {} }),
    signal,
  });
  if (!res.ok) throw await errorDetail(res, "follow-ups");
  return readEvents<StudioEvent>(res, "follow-ups", onEvent);
}

export type StudioIdeas = {
  suggestions: StudioSuggestion[];
  /** One comprehensive request that finishes the site — every page, every link. */
  complete: { label: string; prompt: string } | null;
  /** Links on the built site that currently go nowhere. */
  broken_links?: number;
};

export async function getStudioSuggestions(projectId: string): Promise<StudioIdeas> {
  const res = await call(`${V1}/projects/${projectId}/studio/suggestions`);
  return asJson<StudioIdeas>(res, "suggestions");
}

export async function getStudioCheckpoints(projectId: string): Promise<StudioCheckpoint[]> {
  const res = await call(`${V1}/projects/${projectId}/studio/checkpoints`);
  return asJson(res, "checkpoints");
}

/** Undo is a restore of the version before the latest — `previous`. */
export function studioUndo(projectId: string): Promise<void> {
  return studioRestore(projectId, "previous");
}

export async function studioRestore(projectId: string, checkpoint: string): Promise<void> {
  const res = await call(`${V1}/projects/${projectId}/studio/restores`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ checkpoint_id: checkpoint }),
  });
  await asJson(res, checkpoint === "previous" ? "undo" : "restore");
}

/** The site's pages as paths under the preview: ["/", "/pricing/"]. */
export async function getSitePages(projectId: string): Promise<string[]> {
  const res = await call(`${V1}/projects/${projectId}/studio/pages`);
  return asJson(res, "pages");
}

"use client";

import { startTransition, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";

import {
  advance,
  answerGate,
  follow,
  createProject,
  getAssetPlan,
  getDirections,
  getGate,
  getMadeAssets,
  getProject,
  getSections,
  interview,
  getSitePages,
  type ProjectDetail,
  stopRun,
  type AssetPlanEntry,
  type BlackboardAsset,
  type Direction,
  type GateInfo,
  type RunEvent,
  type Section,
  type GateAnswer,
} from "@/lib/api";
import { BuildFeed } from "@/components/build-feed";
import type { PickedElement } from "@/lib/preview-bridge";
// Lazy: each project needs at most two of these, and loading all four up
// front cost /build its mobile score (see lazy-panels.tsx).
import { BuildCanvas, GatePanel, PreviewPane, StudioPanel } from "@/components/lazy-panels";
import { WorkspaceFrame, WorkspaceShell } from "@/components/workspace-frame";
import { WorkspaceTabs, type TabStatus } from "@/components/workspace-tabs";

type StoredPayload = { prompt: string; urls: string[] };

// The new-project draft the home screen leaves behind. Storage can throw
// (blocked site data); then there is no draft, and the id is resumed.
function readDraft(id: string): string | null {
  try {
    return sessionStorage.getItem(`sparrow:${id}`);
  } catch {
    return null;
  }
}
function hasDraft(id: string | null): boolean {
  return typeof window !== "undefined" && Boolean(id) && readDraft(id ?? "") !== null;
}

/**
 * Wraps a state setter for data that arrives in the background (a plan, an
 * asset list, the site's pages). As urgent updates each re-rendered the whole
 * workspace in one block — measured at 84 ms on Lighthouse's mobile CPU when
 * a project opens; as transitions React renders them in slices.
 */
function inTransition<T>(set: (v: T) => void): (v: T) => void {
  return (v) => startTransition(() => set(v));
}

// "paused" is a resumed project that is NOT blocked on a human: the run
// simply stopped part-way. It must never advance on its own — advancing is
// billable, so it takes an explicit click.
type Phase = "loading" | "interview" | "create" | "run" | "gate" | "paused" | "done" | "error";

const CHAT_MIN = 340;
const CHAT_MAX = 760;

export function BuildWorkspace() {
  const params = useSearchParams();
  const id = params.get("id");
  // Set by a card on the home screen: the project already exists, so the
  // interview and creation steps must be skipped entirely. A bare link
  // (a new tab, a bookmark, a shared URL) has no draft in sessionStorage
  // either, and is a resume too — it used to say "details expired" over a
  // project that was right there on the server.
  const isResume = params.get("resume") === "1" || !hasDraft(params.get("id"));
  // The card already knows whether an export exists; trusting it avoids a
  // "Building preview…" placeholder over a site that is already built.
  const resumeHasPreview = params.get("preview") === "1";

  const [phase, setPhase] = useState<Phase>("loading");
  const [stored, setStored] = useState<StoredPayload | null>(null);
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [spent, setSpent] = useState(0);
  const [gate, setGate] = useState<GateInfo | null>(null);
  const [directions, setDirections] = useState<Direction[] | null>(null);
  const [previewReady, setPreviewReady] = useState(false);
  // The site's own address, from the API: its key changes daily.
  const [siteUrl, setSiteUrl] = useState<string>();
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [stoppedStage, setStoppedStage] = useState<string | null>(null);
  // The page plan, for the live canvas. Written by `compose`, so it does not
  // exist for the first half of a run and is fetched the moment it does.
  const [sections, setSections] = useState<Section[]>([]);
  // The API's reason for refusing the last gate answer, if any.
  const [gateError, setGateError] = useState<string | null>(null);
  // What the run intends to make (the plan, fixed at the asset gate) and what
  // it has actually made (the blackboard's assets, written by the stage).
  // Two lists because they are true at different times: the plan is known
  // minutes before the first file exists.
  const [assetPlan, setAssetPlan] = useState<AssetPlanEntry[]>([]);
  const [madeAssets, setMadeAssets] = useState<BlackboardAsset[]>([]);
  const startedRef = useRef(false);
  // Studio: once the site is finished the sidebar becomes the place to keep
  // changing it. The build log stays one click away rather than disappearing.
  const [showBuildLog, setShowBuildLog] = useState(false);
  // Bumped whenever a studio change lands or is undone, so the preview reloads.
  const [siteVersion, setSiteVersion] = useState(0);
  const [inStudio, setInStudio] = useState(false);
  // Which page of the site the preview shows, and the pages it can show. A
  // studio change jumps the preview to the page it touched.
  const [previewPath, setPreviewPath] = useState("/");
  const [navNonce, setNavNonce] = useState(0);
  const [sitePages, setSitePages] = useState<string[]>([]);
  // Elements the owner clicked in the preview, attached to the next message.
  const [picked, setPicked] = useState<PickedElement[]>([]);
  // The chat column. Its width lives in the CSS variable `--chat-w` (see
  // workspace-frame.tsx), so dragging never re-renders; only whether it is
  // open, and whether a drag is in progress, are state.
  const [chatOpen, setChatOpen] = useState(true);
  const [resizing, setResizing] = useState(false);
  const chatRef = useRef<HTMLElement>(null);
  const dragLeft = useRef(0);
  // Phones show one pane at a time. Read once on mount (this component only
  // renders in the browser), kept current by a listener below.
  const [narrow, setNarrow] = useState(
    () => typeof window !== "undefined" && window.matchMedia("(max-width: 767px)").matches
  );
  const [mobileView, setMobileView] = useState<"chat" | "preview">("chat");
  // False for the first commit, which draws only the shell (the same boxes
  // the server sent). The full workspace then renders as a transition, which
  // React slices; rendered in that first commit it was one 172 ms block on
  // Lighthouse's mobile CPU, the main thing holding /build under 98.
  const [hydrated, setHydrated] = useState(false);
  useEffect(() => {
    startTransition(() => setHydrated(true));
  }, []);

  // One leg of the run: from wherever it's paused to the next gate, the end,
  // or a failure. Re-entered after every gate answer, so the same function
  // both kicks the run off and resumes it.
  //
  // `attach` follows a leg that is already in flight instead of starting one
  // — a run begun from curl, another tab, or this tab before a reload. Same
  // events, same ending; the only difference is which request opens the
  // stream. Everything after the stream closes is identical, which is the
  // point: a followed run reaches its gate on this screen exactly as one
  // started here does.
  async function runLeg(projectId: string, attach = false) {
    setPhase("run");
    let last: RunEvent | null = null;
    const drive = attach ? follow : advance;
    try {
      await drive(projectId, (evt) => {
        last = evt;
        setEvents((prev) => [...prev, evt]);
        setSpent(evt.spent);
        // `compose` is what writes the sections, so this is the first moment
        // there is a page plan to draw. Fetched once, here, rather than
        // polled — the canvas needs it for the rest of the run.
        if (evt.stage === "compose" && evt.kind === "done") {
          getSections(projectId).then(inTransition(setSections));
        }
        // The plan is fixed the moment the assets stage starts (the gate
        // before it is what wrote the decisions), and the blackboard's
        // asset list is complete when the stage ends. Read each once, at the
        // moment it becomes true; `AssetTray` animates the gap between them
        // off the events themselves.
        if (evt.stage === "assets" && evt.kind === "started") {
          getAssetPlan(projectId).then(inTransition(setAssetPlan));
        }
        // Every assets-stage event, not only the last one: the stage
        // checkpoints the blackboard after each asset, so each "{id}
        // generated" is a real file with a real path already recorded. One
        // small GET per asset is what lets the picture appear in the tray
        // the moment it exists, rather than when the whole batch is done.
        if (evt.stage === "assets") {
          getMadeAssets(projectId).then(inTransition(setMadeAssets));
        }
        // The static export exists as soon as BUILD finishes — well before
        // the VERIFY/GATE_PREVIEW that follows it.
        if (evt.stage === "build" && evt.kind === "done") setPreviewReady(true);
      });
    } catch (e) {
      setPhase("error");
      setErrorMessage(e instanceof Error ? e.message : String(e));
      return;
    }

    if (!last) {
      if (attach) {
        // /events ended at once: the run finished between our GET /projects
        // and this call. Not an error — read where it landed instead.
        const g = await getGate(projectId);
        if (g.awaiting) {
          setGate(g);
          if (g.gate === "gate:design") setDirections(await getDirections(projectId));
          setPhase("gate");
        } else {
          setStoppedStage((await getProject(projectId)).stage ?? null);
          setPhase("paused");
        }
        return;
      }
      setPhase("error");
      setErrorMessage("The run ended without reporting anything.");
      return;
    }
    const finalEvent: RunEvent = last;

    if (finalEvent.kind === "failed") {
      setPhase("error");
      setErrorMessage(finalEvent.message);
      return;
    }
    if (finalEvent.kind === "stopped") {
      setStoppedStage(finalEvent.stage ?? null);
      setPhase("paused");
      return;
    }
    if (finalEvent.kind === "awaiting") {
      const g = await getGate(projectId);
      setGate(g);
      if (g.gate === "gate:design") {
        setDirections(await getDirections(projectId));
      }
      setPhase("gate");
      return;
    }
    setPreviewReady(true);
    setPhase("done");
  }

  async function answerAndContinue(payload: GateAnswer) {
    if (!id) return;
    setGateError(null);
    try {
      await answerGate(id, payload);
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      // A 400 is the API refusing THIS answer — the gate is still open and
      // the user can answer it differently. This used to clear the gate
      // before asking and then drop into the error phase, so a refusal
      // left a dead screen with "answer gate failed (400)" and no way back
      // but a reload. Keep the gate up, show the reason on it.
      if (/\b400\b/.test(msg)) {
        setGateError(msg.replace(/^answer gate failed \(400\):\s*/, ""));
        return;
      }
      setPhase("error");
      setErrorMessage(msg);
      return;
    }
    setGate(null);
    setDirections(null);
    // Answering the asset gate is what writes the decisions, so this is the
    // first moment the plan is worth drawing — before the stage even starts.
    if (gate?.gate === "gate:assets") getAssetPlan(id).then(inTransition(setAssetPlan));
    await runLeg(id);
  }

  useEffect(() => {
    if (!id) {
      // eslint-disable-next-line react-hooks/set-state-in-effect -- known debt, AGENTS.md › Known gaps
      setPhase("error");
      setErrorMessage("No project to run — start from the home screen.");
      return;
    }
    const raw = readDraft(id);
    const payload = raw ? (JSON.parse(raw) as StoredPayload) : null;
    if (payload) setStored(payload);

    if (startedRef.current) return;
    startedRef.current = true;
    const pid = id; // narrowed for the functions below

    // Resuming an existing project: read where it actually got to and either
    // show the gate it is blocked on or push it along. Nothing is created.
    // A draft can outlive its project's creation (a reload of the tab that
    // started it): then the project is read, not interviewed again — that
    // re-paid for the brief and opened the preview gate with no preview.
    if (isResume || payload) {
      (async () => {
        try {
          const detail = await getProject(id).catch((e: unknown) => {
            if (!isResume && /\b404\b|not found/i.test(String(e))) return null;
            throw e;
          });
          if (!detail) {
            if (payload) await startNew(payload);
            return;
          }
          // A transition: this one update mounts most of the workspace (the
          // studio, the preview, the plan), and as a plain update React did
          // it in a single 240 ms block on a mid-range phone. As a transition
          // it renders in slices and the page stays responsive throughout.
          startTransition(() => {
            setSpent(detail.spent ?? 0);
            // A resumed project is usually past compose, so the plan is
            // already on the blackboard — draw it immediately rather than
            // waiting for an event that will not come again.
            setSections(
              (detail.blackboard?.sections ?? []).slice().sort((a, b) => a.order - b.order)
            );
            setMadeAssets(detail.blackboard?.assets ?? []);
            if (resumeHasPreview || detail.has_preview) setPreviewReady(true);
            setSiteUrl(detail.preview_url ?? undefined);
            setStoppedStage(detail.stage ?? null);
            setInStudio(Boolean(detail.in_studio));
            if (!payload) {
              const b = detail.blackboard?.brief;
              setStored({
                prompt: b?.product_name?.trim() || b?.offering || id,
                urls: [],
              });
            }
          });
          getAssetPlan(id).then(inTransition(setAssetPlan));
          // Executing right now, on the server. Follow it — this costs
          // nothing and is the whole difference between a live console and
          // one that says "Stopped at sources" over a run extracting
          // sources. Checked BEFORE the gate: a run cannot be at a gate and
          // advancing at once, and this is the state the gate check misses.
          if (detail.advancing) {
            await runLeg(id, true);
            return;
          }
          const g = await getGate(id);
          if (g.awaiting) {
            setGate(g);
            if (g.gate === "gate:design") {
              setDirections(await getDirections(id).catch(() => null));
            }
            startTransition(() => setPhase("gate"));
            return;
          }
          // Not blocked on anyone — the run just stopped. Opening a project
          // must not restart it: /advance costs real model calls, and doing
          // that as a side effect of a click is how spend happens unasked.
          // A transition for the same reason as above: this is the update
          // that mounts the studio panel.
          startTransition(() => setPhase("paused"));
        } catch (e) {
          setPhase("error");
          const msg = e instanceof Error ? e.message : String(e);
          setErrorMessage(
            /\b404\b|not found/i.test(msg)
              ? "This project doesn't exist, or isn't yours — start from the home screen."
              : msg
          );
        }
      })();
      return;
    }

    // A new project: the brief from the draft, then the project, then its
    // first leg. Only reached when the project does not exist yet.
    async function startNew(payload: StoredPayload) {
      try {
        setPhase("interview");
        const iv = await interview(payload.prompt);
        setPhase("create");
        await createProject({
          project_id: pid,
          brief: iv.brief,
          constraints: iv.constraints,
          urls: payload.urls,
        });
      } catch (e) {
        const msg = e instanceof Error ? e.message : String(e);
        // A reload or a second tab on the same project id hits this — the
        // project already exists, which isn't a failure, it's a resume.
        // Check whether the run is already halted at a gate before doing
        // anything else, rather than assuming it needs a fresh leg.
        if (!/\b409\b|already exists/i.test(msg)) {
          setPhase("error");
          setErrorMessage(msg);
          return;
        }
        try {
          const g = await getGate(pid);
          if (g.awaiting) {
            setGate(g);
            if (g.gate === "gate:design") setDirections(await getDirections(pid));
            setPhase("gate");
            return;
          }
        } catch (e2) {
          setPhase("error");
          setErrorMessage(e2 instanceof Error ? e2.message : String(e2));
          return;
        }
      }
      await runLeg(pid);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  // Before anything is built the preview pane has nothing to show, so the
  // open gate takes it — three palettes are judged side by side, not stacked
  // in a 380px column. Once a build exists the preview reclaims the space and
  // the remaining gate (approve / revise) drops back into the sidebar.
  const gateOpen = phase === "gate" && Boolean(gate?.awaiting);
  const gateInMainPane = gateOpen && !previewReady;

  // The stage the run is actually in, as opposed to `phase`, which is the
  // workspace's own state machine. Taken from the last event rather than
  // tracked separately, so it cannot drift from what the feed is showing.
  const liveStage = events.length ? events[events.length - 1].stage : "";
  const liveMessage = events.length ? events[events.length - 1].message : "";

  // While a run is moving and there is nothing built yet, the main pane
  // shows the page being assembled instead of a placeholder. Once an export
  // exists the preview takes it back — a real page beats a drawing of one.
  const showCanvas = phase === "run" && !previewReady;

  // Finished — this run just completed; or a project reopened from the home
  // screen that stopped with its site already built (many runs end at verify
  // with a complete page); or one the studio has already taken over. A run
  // that has just arrived at the preview gate is the same page: it opens in
  // the studio, where the owner's material is asked for and the first edits
  // happen, exactly as it does when it is reopened.
  const studioActive =
    Boolean(id) &&
    (phase === "done" ||
      inStudio ||
      (phase === "gate" && previewReady && gate?.gate === "gate:preview") ||
      (phase === "paused" &&
        previewReady &&
        ["verify", "gate:preview", "done"].includes(stoppedStage ?? "")));

  // The saved width, applied in a layout effect: after the DOM exists but
  // before the workspace paints, so the column never visibly jumps to it.
  useLayoutEffect(() => {
    try {
      const saved = Number(localStorage.getItem("sparrow:chat-width"));
      if (saved >= CHAT_MIN && saved <= CHAT_MAX) setChatWidthVar(saved);
    } catch {
      // storage blocked (private mode): the default width is fine
    }
  }, []);

  useEffect(() => {
    const mq = window.matchMedia("(max-width: 767px)");
    const on = () => setNarrow(mq.matches);
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, []);

  function setChatWidthVar(w: number) {
    document.documentElement.style.setProperty("--chat-w", `${Math.round(w)}px`);
  }
  function currentChatWidth(): number {
    return chatRef.current?.getBoundingClientRect().width ?? 420;
  }

  function startResize(e: React.PointerEvent<HTMLDivElement>) {
    dragLeft.current = chatRef.current?.getBoundingClientRect().left ?? 0;
    setResizing(true);
    // Captured, so the drag keeps working while the pointer is over the
    // preview iframe, which would otherwise swallow every move event.
    e.currentTarget.setPointerCapture(e.pointerId);
  }
  function onResize(e: React.PointerEvent<HTMLDivElement>) {
    if (!resizing) return;
    setChatWidthVar(Math.min(CHAT_MAX, Math.max(CHAT_MIN, e.clientX - dragLeft.current)));
  }
  function endResize(e: React.PointerEvent<HTMLDivElement>) {
    if (!resizing) return;
    setResizing(false);
    e.currentTarget.releasePointerCapture(e.pointerId);
    try {
      localStorage.setItem("sparrow:chat-width", String(Math.round(currentChatWidth())));
    } catch {
      // storage blocked: the width just isn't remembered
    }
  }

  function refreshPages() {
    if (id)
      getSitePages(id)
        .then(inTransition(setSitePages))
        .catch(() => {});
  }

  useEffect(() => {
    if (!previewReady || !id) return;
    refreshPages();
    // Built while this page was open, so the project was never read here.
    if (!siteUrl) {
      getProject(id)
        .then(inTransition((d: ProjectDetail) => setSiteUrl(d.preview_url ?? undefined)))
        .catch(() => {
          // the pane keeps its waiting label; a reload reads it again
        });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [previewReady, id]);

  function openPage(path: string) {
    setPreviewPath(path);
    setNavNonce((n) => n + 1);
  }

  const STAGE_HEADLINE: Record<string, string> = {
    brief: "Reading the brief",
    sources: "Studying your reference sites",
    design: "Choosing a direction",
    compose: "Laying out the page",
    content: "Writing the copy",
    assets: "Preparing the imagery",
    build: "Building the sections",
    verify: "Checking the built page",
  };

  const tabStatus: TabStatus =
    phase === "error"
      ? "error"
      : phase === "gate"
        ? "waiting"
        : phase === "run" || phase === "interview" || phase === "create"
          ? "running"
          : studioActive || phase === "done"
            ? "live"
            : phase === "paused"
              ? "paused"
              : "loading";

  const chat =
    studioActive && !showBuildLog ? (
      <StudioPanel
        attachments={picked}
        onRemoveAttachment={(pid) => setPicked((p) => p.filter((x) => x.id !== pid))}
        onClearAttachments={() => setPicked([])}
        projectId={id || ""}
        title={stored?.prompt ?? "Your site"}
        onSiteChanged={(path) => {
          setPreviewReady(true);
          refreshPages();
          if (path) openPage(path);
          else setSiteVersion((v) => v + 1);
        }}
        onOpenPage={openPage}
        onShowBuildLog={() => setShowBuildLog(true)}
        // The tab bar's spend stayed at the build's figure after studio
        // changes; the office's total includes every agent call.
        onTurnEnded={() => {
          if (id)
            getProject(id)
              .then((d) => startTransition(() => setSpent(d.spent ?? 0)))
              .catch(() => {});
        }}
      />
    ) : (
      <>
        <BuildFeed
          prompt={stored?.prompt ?? "…"}
          urls={stored?.urls ?? []}
          phase={phase}
          events={events}
          spent={spent}
          gate={gate}
          directions={directions}
          errorMessage={errorMessage}
          showGateInline={!gateInMainPane}
          projectId={id || ""}
          stoppedStage={stoppedStage}
          gateError={gateError}
          assetPlan={assetPlan}
          madeAssets={madeAssets}
          previewReady={previewReady}
          liveMessage={liveMessage}
          onStop={id ? () => stopRun(id).catch(() => {}) : undefined}
          onResume={() => id && runLeg(id)}
          onAnswerGate={answerAndContinue}
        />
        {studioActive && showBuildLog && (
          <button
            type="button"
            onClick={() => setShowBuildLog(false)}
            className="absolute bottom-4 left-4 z-10 rounded-md border border-border bg-card px-3 py-1.5 text-sm text-foreground shadow-sm hover:bg-muted"
          >
            Back to editing
          </button>
        )}
      </>
    );

  // On a phone the page pane is hidden until asked for, and is not mounted
  // either: a hidden iframe still loads the whole built site and runs its
  // scripts on this page's main thread.
  const showMain = !narrow || mobileView === "preview";

  const main = !showMain ? null : gateInMainPane && gate ? (
    <div className="h-full overflow-y-auto px-6 py-8">
      <GatePanel
        gate={gate}
        directions={directions}
        layout="wide"
        projectId={id || ""}
        serverError={gateError}
        onAnswerGate={answerAndContinue}
      />
    </div>
  ) : showCanvas ? (
    <BuildCanvas
      sections={sections}
      events={events}
      stage={liveStage}
      headline={STAGE_HEADLINE[liveStage] ?? "Building your site"}
      detail={liveMessage}
      assetPlan={assetPlan}
      madeAssets={madeAssets}
      projectId={id || ""}
    />
  ) : (
    <PreviewPane
      version={siteVersion}
      pages={sitePages}
      path={previewPath}
      navNonce={navNonce}
      onPick={studioActive ? (el) => setPicked((p) => [...p, el].slice(-5)) : undefined}
      ready={previewReady}
      src={previewReady ? siteUrl : undefined}
      waitingLabel={
        phase === "interview"
          ? "Drafting the brief…"
          : phase === "create"
            ? "Creating the project…"
            : phase === "error"
              ? "Run stopped — see the chat"
              : "Building preview…"
      }
    />
  );

  if (!hydrated) return <WorkspaceShell />;

  return (
    <WorkspaceFrame
      chatRef={chatRef}
      chatOpen={chatOpen}
      mobileView={mobileView}
      resizing={resizing}
      tabs={
        <WorkspaceTabs
          title={stored?.prompt ?? "Opening project…"}
          status={tabStatus}
          spent={spent}
          chatOpen={chatOpen}
          onToggleChat={() => setChatOpen((o) => !o)}
          mobileView={mobileView}
          onMobileView={setMobileView}
        />
      }
      chat={chat}
      divider={
        <div
          role="separator"
          aria-orientation="vertical"
          aria-label="Resize chat"
          onPointerDown={startResize}
          onPointerMove={onResize}
          onPointerUp={endResize}
          onPointerCancel={endResize}
          onDoubleClick={() => {
            setChatWidthVar(420);
            try {
              localStorage.setItem("sparrow:chat-width", "420");
            } catch {
              // storage blocked: the width just isn't remembered
            }
          }}
          title="Drag to resize · double-click to reset"
          className="group flex w-2 shrink-0 cursor-col-resize touch-none justify-center max-md:hidden"
        >
          <div
            className={`my-3 w-0.5 rounded-full transition-colors ${
              resizing ? "bg-primary" : "bg-transparent group-hover:bg-primary/50"
            }`}
          />
        </div>
      }
      main={main}
    />
  );
}

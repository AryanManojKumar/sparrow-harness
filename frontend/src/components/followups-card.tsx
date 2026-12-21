"use client";

import { useState } from "react";

import type { Followups, GateAnswer } from "@/lib/api";
import { GatePanel } from "@/components/lazy-panels";
import { Button } from "@/components/ui/button";

/** What the first version put in a slot the owner was never asked about. */
const USED: Record<string, string> = {
  generate: "a generated image",
  wordmark: "your name set as text",
  skip: "left out",
  retracted: "nothing — this was left off the first version",
  failed: "a placeholder — the image could not be made",
};

/** The questions the fast flow held back until the first version existed.
 *  The material gate's own panel, starting from what that version used, so
 *  "leave it as it is" is the answer already selected. */
export function FollowupsCard({
  projectId,
  followups,
  onAnswer,
  onLater,
}: {
  projectId: string;
  followups: Followups;
  onAnswer: (payload: GateAnswer) => void;
  onLater: () => void;
}) {
  const [open, setOpen] = useState(false);
  const options = followups.options.map((o) =>
    o.kind === "fact"
      ? // The draft was withheld from the page; offering it back as the
        // pre-filled answer would put the invented line on it after all.
        { ...o, draft: "", invented: USED.retracted }
      : { ...o, brief: `${o.brief ?? ""} — first version: ${USED[o.used ?? ""] ?? o.used}` }
  );
  const initial: Record<string, string> = {};
  for (const o of followups.options) {
    // A failed generation starts on "generate": the answer that fixes it.
    if (o.asset_id && o.used === "failed") initial[o.asset_id] = "generate";
    else if (o.asset_id && o.used && o.used !== "retracted") initial[o.asset_id] = o.used;
  }
  // Closed by default: open, it was a seventeen-question form above every
  // turn, and a sent message scrolled out of sight under it.
  if (!open) {
    const assets = followups.options.filter((o) => o.kind !== "fact").length;
    const failed = followups.options.filter((o) => o.used === "failed").length;
    const facts = followups.options.length - assets;
    const parts = [
      assets && `${assets} picture${assets === 1 ? "" : "s"}`,
      facts && `${facts} fact${facts === 1 ? "" : "s"}`,
    ].filter(Boolean);
    return (
      <div className="mb-5 rounded-xl border border-primary/30 bg-primary/5 p-3.5">
        <p className="text-sm font-medium text-foreground">Make it yours</p>
        <p className="mb-3 text-xs text-muted-foreground">
          {followups.options.length} thing{followups.options.length === 1 ? "" : "s"} only you can
          give us — {parts.join(" and ")}.
          {failed > 0 && ` ${failed} picture${failed === 1 ? "" : "s"} could not be made yet.`}
        </p>
        <div className="flex gap-2">
          <Button size="sm" onClick={() => setOpen(true)}>
            Add them
          </Button>
          <Button size="sm" variant="ghost" onClick={onLater}>
            Not now
          </Button>
        </div>
      </div>
    );
  }
  return (
    <div className="mb-5">
      <div className="mb-2 flex items-baseline justify-between gap-2">
        <h2 className="text-lg font-semibold tracking-tight text-foreground">Make it yours</h2>
        <button
          type="button"
          onClick={onLater}
          className="text-xs text-muted-foreground hover:text-foreground"
        >
          Not now
        </button>
      </div>
      <GatePanel
        gate={{
          awaiting: true,
          gate: "gate:assets",
          question: followups.question,
          options,
        }}
        directions={null}
        layout="compact"
        projectId={projectId}
        onAnswerGate={onAnswer}
        initialDecisions={initial}
        submitLabel="Put my material on the site"
      />
    </div>
  );
}

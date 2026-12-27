"use client";

import { useEffect } from "react";

import { SparrowMark } from "@/components/sparrow-mark";
import { useWaking, WAKING_TEXT } from "@/components/use-waking";
import { nextPage } from "@/lib/waking";

/** What anyone sees who asks for a page while the server is getting ready. Goes
 *  on to that page by itself. */
export function WakingScreen() {
  const { box, state } = useWaking();

  useEffect(() => {
    if (state !== "ready") return;
    window.location.replace(nextPage(window.location.search, window.location.origin));
  }, [state]);

  const waiting = state === "preparing" || state === "ready";
  return (
    <div className="flex flex-col items-center gap-6 text-center">
      <SparrowMark className="size-11" />
      <h1 aria-live="polite" className="text-2xl font-medium tracking-tight text-foreground">
        {WAKING_TEXT[state]}
      </h1>
      <p className="min-h-6 text-sm text-muted-foreground">
        {waiting && "This takes about a minute."}
      </p>
      <div
        aria-hidden="true"
        className="h-0.5 w-48 overflow-hidden rounded-full bg-border"
        style={{ visibility: waiting ? "visible" : "hidden" }}
      >
        <div className="waking-bar h-full w-1/5 rounded-full bg-primary" />
      </div>
      <div ref={box} className="min-h-16" />
    </div>
  );
}

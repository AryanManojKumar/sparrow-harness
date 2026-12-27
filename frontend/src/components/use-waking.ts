"use client";

import { useEffect, useRef, useState } from "react";
import { frontDoor, prepare, type Waking } from "@/lib/waking";

/** Prepares the server as soon as the page opens. Put `box` on an element where
 *  Cloudflare may show its check. */
export function useWaking() {
  const box = useRef<HTMLDivElement>(null);
  const [state, setState] = useState<Waking>("preparing");
  useEffect(() => {
    if (!box.current) return;
    const left = new AbortController();
    void prepare(frontDoor(box.current), setState, left.signal);
    return () => left.abort();
  }, []);
  return { box, state };
}

export const WAKING_TEXT: Record<Waking, string> = {
  preparing: "Preparing your workspace…",
  ready: "Your workspace is ready.",
  "closed-day": "Sparrow is full for today. Please come back tomorrow.",
  "closed-month": "Sparrow is full for this month. Please come back on the 1st.",
  failed: "Your workspace is taking longer than it should. Please reload the page.",
};

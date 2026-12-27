"use client";

import { useEffect } from "react";
import { installActivity } from "@/lib/activity";

/** Keeps the server on while someone is working (see lib/activity). Mounted on
 *  the signed-in screens; renders nothing. */
export function ActivitySignal() {
  useEffect(() => installActivity(window), []);
  return null;
}

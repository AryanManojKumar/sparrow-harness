"use client";

import { useEffect } from "react";
import { installErrorReporter } from "@/lib/client-errors";

/** Reports crashes in this browser to the office (see lib/client-errors).
 *  Mounted once in the root layout; renders nothing. */
export function ErrorReporter() {
  useEffect(() => installErrorReporter(window), []);
  return null;
}

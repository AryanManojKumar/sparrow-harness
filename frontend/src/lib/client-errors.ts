/**
 * Crashes in this browser, sent to the office (`POST /v1/client-errors`),
 * which logs them and alerts like a server error — otherwise a console that
 * breaks for a user breaks silently. Our own few lines instead of an error
 * SDK: no third-party script, nothing sent anywhere but our own origin, and
 * almost nothing added to the bundle.
 */

/** Most reports one page load may send. A render loop throws thousands of
 *  times a second; the first few say everything. */
export const MAX_REPORTS = 5;

export interface ClientErrorReport {
  message: string;
  stack: string;
  url: string;
}

type Send = (report: ClientErrorReport) => void;

/** Plain fetch, not `call()`: a report must never trigger the sign-in
 *  redirect or throw a second error. keepalive lets it outlive a reload. */
function send(report: ClientErrorReport): void {
  fetch("/api/v1/client-errors", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(report),
    keepalive: true,
  }).catch(() => {
    // A report that cannot be delivered must not become an error of its own.
  });
}

/** A reporter that sends each distinct message once, at most MAX_REPORTS. */
export function createReporter(path: () => string, deliver: Send = send) {
  const sent = new Set<string>();
  return (message: string, stack = ""): boolean => {
    if (!message || sent.size >= MAX_REPORTS || sent.has(message)) return false;
    sent.add(message);
    // The path only: a query string is not ours to send.
    deliver({
      message: message.slice(0, 500),
      stack: stack.slice(0, 4000),
      url: path().slice(0, 500),
    });
    return true;
  };
}

/** What a rejected promise's reason says, whatever was thrown. */
export function describeReason(reason: unknown): [string, string] {
  if (reason instanceof Error) return [reason.message || reason.name, reason.stack ?? ""];
  return [String(reason), ""];
}

/** Listen for uncaught errors and rejections; returns the cleanup. */
export function installErrorReporter(win: Window, deliver: Send = send): () => void {
  const report = createReporter(() => win.location.pathname, deliver);
  const onError = (e: ErrorEvent) => {
    const err: unknown = e.error;
    report(e.message, err instanceof Error ? (err.stack ?? "") : "");
  };
  const onRejection = (e: PromiseRejectionEvent) => report(...describeReason(e.reason));
  win.addEventListener("error", onError);
  win.addEventListener("unhandledrejection", onRejection);
  return () => {
    win.removeEventListener("error", onError);
    win.removeEventListener("unhandledrejection", onRejection);
  };
}

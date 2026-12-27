import type { Metadata } from "next";

import { ConsoleBackdrop } from "@/components/console-backdrop";
import { SparrowMark } from "@/components/sparrow-mark";
import { StartPrompt } from "@/components/start-prompt";

export const metadata: Metadata = { title: "Start building · sparrow" };

/** Static: the front door serves it while the server is still waking. Plain
 *  links on purpose — the pages they open are not all served by the same place. */
export default function Start() {
  return (
    <div className="flex min-h-screen flex-col">
      <ConsoleBackdrop />
      <header className="flex items-center justify-between px-6 py-5">
        <a href="/welcome" className="flex items-center gap-2.5 text-lg font-medium">
          <SparrowMark className="size-7" />
          sparrow
        </a>
        <a href="/auth/login?returnTo=/" className="font-medium hover:underline">
          Sign in
        </a>
      </header>
      <main className="flex flex-1 items-center justify-center px-6 pb-24">
        <StartPrompt />
      </main>
    </div>
  );
}

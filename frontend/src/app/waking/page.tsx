import type { Metadata } from "next";

import { ConsoleBackdrop } from "@/components/console-backdrop";
import { WakingScreen } from "@/components/waking-screen";

export const metadata: Metadata = {
  title: "Preparing your workspace · sparrow",
  robots: { index: false },
};

export default function Waking() {
  return (
    <main className="flex min-h-screen items-center justify-center px-6">
      <ConsoleBackdrop />
      <WakingScreen />
    </main>
  );
}

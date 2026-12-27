import type { Metadata } from "next";
import { Funnel_Display } from "next/font/google";

import { ConsoleBackdrop } from "@/components/console-backdrop";
import { SparrowMark } from "@/components/sparrow-mark";
import { Button } from "@/components/ui/button";
import { Assembly } from "@/components/welcome/assembly";
import { Film } from "@/components/welcome/film";
import { ScrollProgress } from "@/components/welcome/scroll-progress";
import { Showcase } from "@/components/welcome/showcase";
import "./welcome.css";

const display = Funnel_Display({
  subsets: ["latin"],
  variable: "--font-welcome",
});

export const metadata: Metadata = {
  title: "Sparrow: websites that don't look like everyone else's",
  description:
    "Describe your business, approve the plan, and get a website designed around your own words, photos and facts.",
};

// Auth0's own routes (src/proxy.ts), so plain links: a client-side navigation
// or a prefetch would start a sign-in nobody asked for.
const SIGN_IN = "/auth/login?returnTo=/";

function StartBuilding() {
  return (
    <Button asChild className="h-13 rounded-full px-8 text-base">
      <a href="/start">Start building</a>
    </Button>
  );
}

/** Everything a visitor sees before signing in, under the console's own sky.
 *  Static: opening it costs no API call and no model call. */
export default function Welcome() {
  return (
    <div className={`welcome ${display.variable}`}>
      <ConsoleBackdrop />
      <header className="welcome-header">
        <span className="flex items-center gap-2.5 text-lg font-medium">
          <SparrowMark className="size-7" />
          sparrow
        </span>
        <a href={SIGN_IN} className="welcome-signin">
          Sign in
        </a>
      </header>

      <main>
        <ScrollProgress mode="exit" className="hero">
          <div className="hero-frame">
            <Film name="takeoff" eager once />
          </div>
          <div className="hero-copy">
            <div>
              <h1 className="welcome-display hero-title">
                Describe your business. <br className="max-sm:hidden" />
                Get a site that&rsquo;s only yours.
              </h1>
              <p className="hero-line">Designed around your own words, photos and facts.</p>
            </div>
            <StartBuilding />
          </div>
        </ScrollProgress>

        <Assembly />
        <Showcase />

        <section className="finale">
          <Film name="flight" />
          <div className="finale-copy">
            <h2 className="welcome-display finale-title">Yours is next.</h2>
            <StartBuilding />
          </div>
          <footer className="welcome-footer">
            <span className="flex items-center gap-2">
              <SparrowMark className="size-5 text-current" /> sparrow
            </span>
            <span>Umbra Flats and Kettle &amp; Kiln are example businesses.</span>
          </footer>
        </section>
      </main>
    </div>
  );
}

import type { Metadata } from "next";
import { Hedvig_Letters_Serif } from "next/font/google";

import { SparrowMark } from "@/components/sparrow-mark";
import { Button } from "@/components/ui/button";
import { Assembly } from "@/components/welcome/assembly";
import { Film } from "@/components/welcome/film";
import { ScrollProgress } from "@/components/welcome/scroll-progress";
import { Showcase } from "@/components/welcome/showcase";
import "./welcome.css";

const display = Hedvig_Letters_Serif({
  subsets: ["latin"],
  weight: "400",
  variable: "--font-welcome",
});

export const metadata: Metadata = {
  title: "Sparrow: websites that don't look like everyone else's",
  description:
    "Describe your business, approve the plan, and get a website designed around your own words, photos and facts.",
};

// Auth0's own routes (src/proxy.ts), so plain links: a client-side navigation
// or a prefetch would start a sign-in nobody asked for.
const SIGN_UP = "/auth/login?screen_hint=signup&returnTo=/";
const SIGN_IN = "/auth/login?returnTo=/";

function StartBuilding() {
  return (
    <Button asChild className="h-12 rounded-full px-7 text-base">
      <a href={SIGN_UP}>Start building</a>
    </Button>
  );
}

/** Everything a visitor sees before signing in. Static: opening it costs no
 *  API call and no model call. */
export default function Welcome() {
  return (
    <div className={`welcome ${display.variable}`}>
      <header className="welcome-header">
        <span className="flex items-center gap-2.5 text-lg">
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
            <Film name="flight" eager />
          </div>
          <div className="hero-copy">
            <h1 className="welcome-display hero-title">
              Describe your business.
              <br />
              Get a website that doesn&rsquo;t look like everyone else&rsquo;s.
            </h1>
            <div className="mt-9 flex flex-wrap items-center gap-x-7 gap-y-4">
              <StartBuilding />
              <a href="#sites" className="welcome-textlink">
                See what it has made
              </a>
            </div>
          </div>
        </ScrollProgress>

        <Assembly />
        <Showcase />

        <section className="finale">
          <Film name="away" once />
          <div className="finale-copy">
            <h2 className="welcome-display text-5xl sm:text-6xl lg:text-8xl">Yours is next.</h2>
            <StartBuilding />
          </div>
        </section>
      </main>

      <footer className="welcome-footer">
        <span className="flex items-center gap-2 text-foreground">
          <SparrowMark className="size-5" /> sparrow
        </span>
        <span>Umbra Flats and Kettle &amp; Kiln are example businesses.</span>
      </footer>
    </div>
  );
}

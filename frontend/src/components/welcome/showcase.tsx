import Image from "next/image";
import { ArrowUpRight } from "lucide-react";

import { ScrollProgress } from "@/components/welcome/scroll-progress";

/** `slug` is the site's name in the office's `SPARROW_SHOWCASE`; `travel` is
 *  how far down its page the screen scrolls, in % of the capture's height. */
const SITES = [
  {
    slug: "core",
    name: "Core by Clare Smyth",
    line: "The Notting Hill restaurant, built around its own photographs.",
    page: "/welcome/core-page.webp",
    height: 7316,
    travel: 58,
    turn: -1,
  },
  {
    slug: "umbra-flats",
    name: "Umbra Flats",
    line: "Nine glass-roofed cabins around a telescope dome, for people who travel to see the dark. An example business.",
    page: "/welcome/umbra-page.webp",
    height: 5632,
    travel: 62,
    turn: 1,
  },
  {
    slug: "kettle-kiln",
    name: "Kettle & Kiln",
    line: "A neighbourhood café in Bengaluru with a quiet reading room upstairs. An example business.",
    page: "/welcome/kettle-page.webp",
    height: 3465,
    travel: 66,
    turn: -1,
  },
] as const;

export function Showcase() {
  return (
    <div id="sites" className="showcase">
      <h2 className="welcome-display showcase-title">
        Three sites.
        <br />
        Nothing alike.
      </h2>

      {SITES.map((site) => (
        <ScrollProgress key={site.slug} mode="through" className="showcase-site">
          <a
            href={`/showcase/${site.slug}`}
            target="_blank"
            rel="noopener noreferrer"
            className="showcase-link"
            style={{ "--turn": site.turn, "--travel": site.travel } as React.CSSProperties}
          >
            <span className="showcase-screen">
              <Image
                src={site.page}
                alt={`The ${site.name} website`}
                width={1280}
                height={site.height}
                sizes="(min-width: 1280px) 1120px, 92vw"
              />
            </span>
            <span className="showcase-caption">
              <span className="welcome-display block text-3xl lg:text-4xl">{site.name}</span>
              <span className="mt-3 block max-w-md text-pretty text-muted-foreground">
                {site.line}
              </span>
              <span className="showcase-open">
                Open the site <ArrowUpRight className="size-4" />
              </span>
            </span>
          </a>
        </ScrollProgress>
      ))}
    </div>
  );
}

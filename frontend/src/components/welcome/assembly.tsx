import Image from "next/image";

import { ScrollProgress } from "@/components/welcome/scroll-progress";

/**
 * How it works, shown rather than told: the parts of a page Sparrow really
 * built (the home page of Core by Clare Smyth, captured element by element) hang apart in
 * space and settle into the finished page as the reader scrolls through the
 * three steps. The movement is all in welcome.css, driven by `--p`.
 */

/** Position and size in % of the page; how far it floats in px, and where it
 *  sits in the order of landing. Boxes are measured from the capture. */
const LAYERS = [
  { name: "photo", at: [49.03, 17.99, 50.97], px: [1101, 930], float: [90, -40, 210], lands: 0 },
  { name: "nav", at: [4.17, 7.94, 91.67], px: [1980, 74], float: [0, -70, 330], lands: 1 },
  { name: "title", at: [4.21, 28.57, 31.16], px: [673, 291], float: [-90, -30, 300], lands: 2 },
  { name: "text", at: [4.17, 58.73, 40.65], px: [878, 419], float: [-150, 90, 150], lands: 3 },
  { name: "bar", at: [0, 0, 100], px: [2160, 51], float: [0, -88, 372], lands: 1 },
  { name: "button", at: [4.17, 70.37, 23.15], px: [500, 74], float: [190, 60, 330], lands: 4 },
] as const;

const STEPS = [
  {
    title: "Describe your business",
    body: "What you do, who it is for, and two websites you like.",
    note: "A few sentences are enough to begin.",
  },
  {
    title: "Bring your own photos",
    body: "Sparrow comes back with a plan: design directions, the words, and a list of the pictures it needs.",
    note: "Upload your logo and your photos, and fix any fact. The build waits for your yes.",
  },
  {
    title: "Get your site",
    body: "Every photo on this page is the restaurant’s own.",
    note: "Want something different? Point at it and say what to change.",
  },
] as const;

export function Assembly() {
  return (
    <ScrollProgress mode="pin" id="how" className="assembly">
      <div className="assembly-view">
        <div className="assembly-steps">
          <h2 className="sr-only">How it works</h2>
          <ol>
            {STEPS.map((step, i) => (
              <li
                key={step.title}
                className="assembly-step"
                style={{ "--i": i } as React.CSSProperties}
              >
                <h3 className="welcome-display text-4xl lg:text-5xl">{step.title}</h3>
                <p className="mt-5 text-lg leading-relaxed text-foreground/90">{step.body}</p>
                <p className="mt-3 leading-relaxed text-muted-foreground">{step.note}</p>
              </li>
            ))}
          </ol>
        </div>

        <div
          className="assembly-stage"
          role="img"
          aria-label="The Core by Clare Smyth home page coming together from its separate parts"
        >
          <div className="assembly-page">
            {LAYERS.map(({ name, at, px, float, lands }, order) => (
              <div
                key={name}
                className="assembly-layer"
                data-layer={name}
                style={
                  {
                    left: `${at[0]}%`,
                    top: `${at[1]}%`,
                    width: `${at[2]}%`,
                    "--x": float[0],
                    "--y": float[1],
                    "--z": float[2],
                    "--lands": lands,
                    "--order": order + 1,
                  } as React.CSSProperties
                }
              >
                <Image
                  src={`/welcome/core-${name}.webp`}
                  alt=""
                  width={px[0]}
                  height={px[1]}
                  sizes="(min-width: 1024px) 60vw, 100vw"
                />
              </div>
            ))}
          </div>
        </div>
      </div>
    </ScrollProgress>
  );
}

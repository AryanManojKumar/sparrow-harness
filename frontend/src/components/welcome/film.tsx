"use client";

import Image from "next/image";
import { Pause, Play } from "lucide-react";
import { useEffect, useRef, useState } from "react";

/** The narrower cut for upright screens; welcome.css switches on the same query. */
function fileOf(name: string): string {
  const phone = window.matchMedia("(max-aspect-ratio: 1/1)").matches;
  return `/welcome/${name}${phone ? "-phone" : ""}.mp4`;
}

/** Seconds before the end of a film at which the one after it is fetched. */
const FETCH_NEXT_AT = 3;

/** How long after the page has loaded the first film may start, in ms. Started
 *  at once, it landed on the browser's first drawing of the page, and the two
 *  together held the page still for about a third longer. */
const SETTLE_MS = 1000;

/**
 * A silent film. The still is what the page loads and is measured on; the
 * film is fetched only after the page has finished loading and only when
 * `visible` of it is on screen, then fades in over the still, which is its
 * first frame: with any other frame, two sparrows show while one fades into
 * the other.
 *
 * It loops. With `then`, it plays once and hands over to that second film,
 * which starts on its last frame and loops: resting on the last frame left the
 * sparrow stuck in mid-air.
 *
 * People who asked for less motion or less data keep the still. Everyone else
 * gets a pause button, because it moves for longer than five seconds. A film
 * with a `label` says something, so its play button is there for everybody.
 */
export function Film({
  name,
  then,
  label,
  eager = false,
  visible = 0,
}: {
  name: string;
  then?: string;
  label?: string;
  eager?: boolean;
  visible?: number;
}) {
  const first = useRef<HTMLVideoElement>(null);
  const second = useRef<HTMLVideoElement>(null);
  const stopped = useRef(false);
  const [playing, setPlaying] = useState(false);
  const [ready, setReady] = useState(false);
  const [handedOver, setHandedOver] = useState(false);

  /** The film on screen now. */
  function current() {
    return first.current?.ended ? second.current : first.current;
  }

  function play() {
    const video = current();
    if (!video) return;
    if (!video.src) video.src = fileOf(video === second.current && then ? then : name);
    // A browser may refuse to autoplay (battery saver): the still stays.
    video.play().catch(() => undefined);
  }

  const playRef = useRef(play);
  useEffect(() => {
    const video = first.current;
    const saver = (navigator as Navigator & { connection?: { saveData?: boolean } }).connection;
    if (!video || saver?.saveData) return;
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;

    const seen = new IntersectionObserver(
      ([entry]) => {
        if (!entry.isIntersecting || entry.intersectionRatio < visible) {
          first.current?.pause();
          second.current?.pause();
        } else if (!stopped.current) playRef.current();
      },
      { threshold: visible }
    );
    let settle: ReturnType<typeof setTimeout> | undefined;
    const start = () => {
      settle = setTimeout(() => seen.observe(video), SETTLE_MS);
    };
    if (document.readyState === "complete") start();
    else window.addEventListener("load", start, { once: true });
    return () => {
      clearTimeout(settle);
      seen.disconnect();
      window.removeEventListener("load", start);
    };
  }, [visible]);

  function toggle() {
    stopped.current = playing;
    if (playing) current()?.pause();
    else play();
  }

  const shared = {
    muted: true,
    playsInline: true,
    preload: "none",
    "aria-hidden": true,
    tabIndex: -1,
    onPause: () => setPlaying(false),
  } as const;

  return (
    <>
      <div className="film">
        <Image
          src={`/welcome/${name}.jpg`}
          alt={label ?? ""}
          fill
          sizes="100vw"
          // The page's largest picture: `preload` alone fetched it at low
          // priority, behind the scripts.
          loading={eager ? "eager" : "lazy"}
          fetchPriority={eager ? "high" : undefined}
          className="film-still"
        />
        {then && (
          <video
            {...shared}
            ref={second}
            loop
            data-ready={handedOver}
            onPlaying={() => {
              setHandedOver(true);
              setPlaying(true);
            }}
          />
        )}
        <video
          {...shared}
          ref={first}
          loop={!then}
          data-ready={ready}
          data-over={handedOver}
          onPlaying={() => {
            setReady(true);
            setPlaying(true);
          }}
          onTimeUpdate={(e) => {
            // Fetched shortly before the join, so there is no wait at it. Two
            // films at once while the page starts cost it about 7 points.
            const next = second.current;
            const left = e.currentTarget.duration - e.currentTarget.currentTime;
            if (!then || !next || next.src || left > FETCH_NEXT_AT) return;
            next.src = fileOf(then);
            next.preload = "auto";
          }}
          onEnded={() => {
            if (!stopped.current) play();
          }}
        />
      </div>
      {(ready || label) && (
        <button
          type="button"
          onClick={toggle}
          aria-label={`${playing ? "Pause" : "Play"} the ${label ? "film" : "background film"}`}
          className="film-toggle"
        >
          {playing ? <Pause className="size-3.5" /> : <Play className="size-3.5" />}
        </button>
      )}
    </>
  );
}

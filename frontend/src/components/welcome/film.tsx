"use client";

import Image from "next/image";
import { Pause, Play } from "lucide-react";
import { useEffect, useRef, useState } from "react";

/**
 * A background film. The still is what the page loads and is measured on; the
 * film is fetched only after the page has finished loading and only when it is
 * near the screen, then fades in over the still, which is its first frame: with
 * any other frame, two sparrows show while one fades into the other. `once`
 * plays it a single time, as the reader arrives, and rests on the last frame.
 *
 * People who asked for less motion or less data keep the still. Everyone else
 * gets a pause button, because it moves for longer than five seconds.
 */
export function Film({
  name,
  eager = false,
  once = false,
}: {
  name: string;
  eager?: boolean;
  once?: boolean;
}) {
  const ref = useRef<HTMLVideoElement>(null);
  const stopped = useRef(false);
  const [playing, setPlaying] = useState(false);
  const [ready, setReady] = useState(false);
  const [ended, setEnded] = useState(false);

  useEffect(() => {
    const video = ref.current;
    const saver = (navigator as Navigator & { connection?: { saveData?: boolean } }).connection;
    if (!video || saver?.saveData) return;
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;

    const seen = new IntersectionObserver(
      ([entry]) => {
        if (!entry.isIntersecting) return video.pause();
        if (!video.src) {
          const phone = window.matchMedia("(max-aspect-ratio: 1/1)").matches;
          video.src = `/welcome/${name}${phone ? "-phone" : ""}.mp4`;
        }
        // A browser may refuse to autoplay (battery saver): the still stays.
        if (!stopped.current && !video.ended) video.play().catch(() => undefined);
      },
      { threshold: once ? 0.4 : 0 }
    );
    const start = () => seen.observe(video);
    if (document.readyState === "complete") start();
    else window.addEventListener("load", start, { once: true });
    return () => {
      seen.disconnect();
      window.removeEventListener("load", start);
    };
  }, [name, once]);

  function toggle() {
    const video = ref.current;
    if (!video) return;
    stopped.current = !video.paused;
    if (video.paused) video.play().catch(() => undefined);
    else video.pause();
  }

  return (
    <>
      <div className="film">
        <Image
          src={`/welcome/${name}.jpg`}
          alt=""
          fill
          sizes="100vw"
          preload={eager}
          className="film-still"
        />
        <video
          ref={ref}
          muted
          loop={!once}
          playsInline
          preload="none"
          aria-hidden="true"
          tabIndex={-1}
          data-ready={ready}
          onPlaying={() => {
            setReady(true);
            setPlaying(true);
          }}
          onPause={() => setPlaying(false)}
          onEnded={() => setEnded(true)}
        />
      </div>
      {ready && !ended && (
        <button
          type="button"
          onClick={toggle}
          aria-label={playing ? "Pause the background film" : "Play the background film"}
          className="film-toggle"
        >
          {playing ? <Pause className="size-3.5" /> : <Play className="size-3.5" />}
        </button>
      )}
    </>
  );
}

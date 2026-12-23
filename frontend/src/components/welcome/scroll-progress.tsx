"use client";

import { useEffect, useRef } from "react";

/**
 * The landing page's only scroll code: writes how far the reader is through
 * this section to `--p` (0 to 1) on its own element, and the stylesheet turns
 * that number into 3D. Nothing re-renders, and the loop sleeps once the eased
 * value has arrived, for the reasons given in pointer-glow.tsx.
 *
 * - `exit`:    0 at rest, 1 once scrolled past. The hero.
 * - `pin`:     over the extra height of a section with a sticky child.
 * - `through`: from entering at the bottom to leaving at the top.
 *
 * `--mx` / `--my` (-1 to 1) follow the cursor, so a scene leans towards it.
 */
type Mode = "exit" | "pin" | "through";

function measure(el: HTMLElement, mode: Mode): number {
  const { top, height } = el.getBoundingClientRect();
  const view = window.innerHeight;
  const raw =
    mode === "exit"
      ? -top / height
      : mode === "pin"
        ? -top / Math.max(1, height - view)
        : (view - top) / (view + height);
  return Math.min(1, Math.max(0, raw));
}

export function ScrollProgress({
  mode,
  className,
  id,
  children,
}: {
  mode: Mode;
  className?: string;
  id?: string;
  children: React.ReactNode;
}) {
  const ref = useRef<HTMLElement>(null);

  useEffect(() => {
    const el = ref.current;
    if (!el || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;

    const names = ["--p", "--mx", "--my"] as const;
    const target = [measure(el, mode), 0, 0];
    const now = [...target];
    let frame = 0;
    let near = false;

    function paint() {
      names.forEach((name, i) => el?.style.setProperty(name, now[i].toFixed(4)));
    }
    function tick() {
      let moving = false;
      for (let i = 0; i < now.length; i++) {
        const gap = target[i] - now[i];
        const settled = Math.abs(gap) < 0.0005;
        now[i] = settled ? target[i] : now[i] + gap * (i === 0 ? 0.14 : 0.06);
        moving ||= !settled;
      }
      paint();
      frame = moving ? requestAnimationFrame(tick) : 0;
    }
    function wake() {
      if (near && !frame) frame = requestAnimationFrame(tick);
    }
    function onScroll() {
      if (!el || !near) return;
      target[0] = measure(el, mode);
      wake();
    }
    function onMove(e: PointerEvent) {
      if (e.pointerType !== "mouse") return;
      target[1] = (e.clientX / window.innerWidth) * 2 - 1;
      target[2] = (e.clientY / window.innerHeight) * 2 - 1;
      wake();
    }

    // Sections off screen do no work at all.
    const seen = new IntersectionObserver(
      ([entry]) => {
        near = entry.isIntersecting;
        if (near) onScroll();
      },
      { rootMargin: "20% 0px" }
    );
    seen.observe(el);
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", onScroll);
    window.addEventListener("pointermove", onMove, { passive: true });
    return () => {
      cancelAnimationFrame(frame);
      seen.disconnect();
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", onScroll);
      window.removeEventListener("pointermove", onMove);
    };
  }, [mode]);

  return (
    <section ref={ref} id={id} className={className}>
      {children}
    </section>
  );
}

import { cn } from "@/lib/utils";

/**
 * The console's mark. One path, `currentColor` — no image request, no flash,
 * recolors with the theme for free. Lives centered above the prompt box until
 * the first keystroke, then leaves for the session (see PromptConsole).
 */
export function SparrowMark({ className }: { className?: string }) {
  return (
    <svg
      viewBox="0 0 64 64"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={cn("text-foreground", className)}
      aria-hidden="true"
    >
      <path
        d="M6.47 9.39C15.59 13.41 24.77 17.91 32.43 22.21Q35.74 24.10 37.32 27.29L40.42 33.13A8.99 8.99 0 0 1 56.13 32.90L62 36.20L56.98 39.87C55.28 43.12 51.52 46.85 46.37 49.17C34.26 54.61 16.41 51.80 2 50.45C10.49 48.86 18.94 46.06 26.01 41.45C16.97 29.43 10.98 19.24 6.47 9.39Z"
        fill="currentColor"
      />
    </svg>
  );
}

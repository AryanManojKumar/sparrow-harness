"use client";

import { useEffect, useState } from "react";
import { ArrowRight, Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { useWaking, WAKING_TEXT } from "@/components/use-waking";
import { PROMPT_MAX, saveFirstPrompt } from "@/lib/first-prompt";

// Auth0's route (src/proxy.ts): a full page load, never a client navigation.
const SIGN_UP = "/auth/login?screen_hint=signup&returnTo=/";

/** The first thing a new visitor does. The server gets ready while they type,
 *  and what they typed is waiting in the prompt box after they sign up. */
export function StartPrompt() {
  const { box, state } = useWaking();
  const [text, setText] = useState("");
  const [going, setGoing] = useState(false);
  const stopped = state !== "preparing" && state !== "ready";

  useEffect(() => {
    if (!going || state !== "ready") return;
    window.location.assign(new URL(SIGN_UP, window.location.origin).toString());
  }, [going, state]);

  function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!text.trim() || going || stopped) return;
    saveFirstPrompt(text.trim());
    setGoing(true);
  }

  return (
    <form onSubmit={handleSubmit} className="w-full max-w-2xl">
      <h1 className="mb-8 text-center text-3xl font-medium tracking-tight text-foreground sm:text-4xl">
        <label htmlFor="first-prompt">What is your business?</label>
      </h1>
      <div className="rounded-2xl border border-border bg-card/60 p-4 shadow-2xl shadow-black/40 backdrop-blur-sm">
        <Textarea
          id="first-prompt"
          autoFocus
          value={text}
          onChange={(e) => setText(e.target.value)}
          maxLength={PROMPT_MAX}
          rows={4}
          placeholder="A small bakery in Pune. We make sourdough and take orders for birthdays…"
          className="min-h-28"
        />
        <div className="mt-2 flex min-h-10 items-center justify-between gap-4">
          <span aria-live="polite" className="text-xs text-muted-foreground">
            {going || stopped
              ? WAKING_TEXT[state]
              : "Say it in your own words. You can change it later."}
          </span>
          <Button type="submit" disabled={!text.trim() || going || stopped}>
            Continue
            {going ? <Loader2 className="animate-spin" /> : <ArrowRight />}
          </Button>
        </div>
      </div>
      <div ref={box} className="mt-4 flex min-h-16 justify-center" />
    </form>
  );
}

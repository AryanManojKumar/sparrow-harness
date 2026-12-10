"""voiceowl-site: VoiceOwl's own facts and logos, through the office HTTP API.

The material is voiceowl.ai as published (home and about pages, fetched
2026-11-26): its logo, its customer and backer logos, its compliance badges,
and the figures it states. Every other image is generated. voiceowl.ai itself
is not a reference; the references are enterprise voice-AI sites.

Runs to the next gate that needs judgement and prints that gate. Answer it
with POST /projects/{pid}/gate, then run this again to continue.

    cd backend && uv run python ../experiments/voiceowl-site/run_api.py
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
API = os.environ.get("SPARROW_API", "http://localhost:8000")
PID = os.environ.get("VO_PID", "voiceowl-ai")

BRIEF = dict(
    project_id=PID,
    product_name="VoiceOwl",
    category="Enterprise generative-AI voice agent platform — B2B SaaS landing page",
    offering=(
        "VoiceOwl (voiceowl.ai, Voiceowl bot Pvt. Ltd.) is India's first purpose-built "
        "generative-AI contact center for enterprises: voice virtual agents with a "
        "human-like experience that close more calls and automate contact-center "
        "operations across sales and support. Four solutions: GENERATE — Gen-AI lead "
        "generation that bridges marketing and sales, scales outbound campaigns and cuts "
        "cost; VERIFY — verifies B2B leads, contacts and designations 1000x faster, in one "
        "click; CONNECT — voice agents navigate IVR systems and gatekeepers and hand a "
        "smooth transition to a live human agent; QUALIFY — automates lead qualification "
        "and gives sales reps AI-assured leads in real time. Also RCM (revenue cycle "
        "management). Industries served: BFSI, NBFC, ABM, database, demand generation, "
        "e-commerce, recruitment, logistics. Capabilities: control center and analytics, "
        "quicker turnaround, fast flexible deployment, cost optimization, hyper "
        "personalization, round-the-clock support, multilingual (135+ languages and "
        "dialects, speech recognition and response), omnichannel, pre-trained "
        "industry models. Proof of concept in 48-72 hours and initial launch within one "
        "week. Stated outcomes: 5X revenue growth, 10X more meaningful conversations, "
        "200M+ customer interactions, 60% operational cost reduction. Security and "
        "compliance: ISO 27001, AICPA SOC, GDPR, DPDP Act 2023; helps enterprises comply "
        "with HIPAA, PCI, FERPA, GDPR and DPDPA. Customers whose logos it shows: HDFC "
        "ERGO, Kotak Life, BeyondCodes, Facile, Techmedia, Univo, Vereigen Media; an HDFC "
        "ERGO General Insurance case study exists. Backed by Silverneedle Ventures and "
        "ElevenLabs Grants. Founded 2023, 20+ team members. Executive team: Vivek Jain "
        "(Founder and CEO), Ruchika Drabla Keshwani (Co-founder and COO), Piyush Keshwani "
        "(Co-founder and CTO). Values: customer first, privacy first, committed to "
        "excellence, culture of growth."),
    audience=(
        "Heads of sales, customer experience and contact-center operations at Indian and "
        "global enterprises — insurers, banks and NBFCs, B2B demand-generation and data "
        "companies, e-commerce and logistics — who run high-volume calling and want "
        "voice agents that convert and resolve, not IVR trees."),
    tone=(
        "Confident, concrete and enterprise-grade — a deep-tech company that shows what "
        "the agent does on a call and backs it with numbers it has actually earned. Warm, "
        "not cold; never hype."),
    primary_action="Book a demo",
    secondary_action="See how it works",
    constraints=[
        "use only the figures, customers, backers, certifications and people named in "
        "the brief — do not invent any other number, customer, testimonial, quote, "
        "integration, award, price or case-study result",
        "the brand colours come from the VoiceOwl logo: a deep navy wordmark, with teal, "
        "bright blue, crimson and yellow in the mark",
        "generated imagery is illustrative — never present it as a real VoiceOwl "
        "dashboard, customer or person",
    ],
    urls=["https://elevenlabs.io/agents", "https://www.sarvam.ai/", "https://sierra.ai/"],
    main_reference="https://elevenlabs.io/agents",
)


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def advance(c: httpx.Client) -> None:
    with c.stream("POST", f"/projects/{PID}/advance", timeout=None) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if not line.startswith("data: "):
                continue
            e = json.loads(line[6:])
            k = e.get("kind")
            if k in ("started", "done", "failed", "awaiting", "blocked", "stopped") \
                    or e.get("cost"):
                log(f"{e.get('stage')} · {k} · {str(e.get('message'))[:240]}"
                    + (f" · ${e['cost']:.3f}" if e.get("cost") else ""))
            if k == "failed":
                raise SystemExit(f"failed: {e.get('message')}")


def main() -> None:
    with httpx.Client(base_url=API, timeout=120) as c:
        if c.get(f"/projects/{PID}").status_code == 404:
            c.post("/projects", json=BRIEF).raise_for_status()
            log(f"created {PID}")
        while True:
            gate = c.get(f"/projects/{PID}/gate").json()
            if not gate.get("awaiting"):
                advance(c)
                gate = c.get(f"/projects/{PID}/gate").json()
                if not gate.get("awaiting"):
                    break
            if gate["gate"] == "gate:brief":
                c.post(f"/projects/{PID}/gate",
                       json={"product_name": BRIEF["product_name"]}).raise_for_status()
                log("gate:brief → VoiceOwl")
                continue
            (HERE / f"gate-{gate['gate'].split(':')[-1]}.json").write_text(
                json.dumps(gate, indent=2))
            log(f"STOPPED at {gate['gate']} — saved gate JSON")
            break
        info = c.get(f"/projects/{PID}").json()
        log(f"spent ${info.get('spent')} · preview http://localhost:3000/projects/{PID}/preview/")


if __name__ == "__main__":
    sys.exit(main())

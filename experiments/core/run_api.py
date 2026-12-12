"""core: Core by Clare Smyth (London, three Michelin stars), through the fast flow.

The material is corebyclaresmyth.com as published (home, about, menus and
chef's table pages, fetched 2026-12-09): its facts, menus and prices, and its
own photographs, posted with the prompt so the first version is built on them.
The logo is held back and given as a follow-up after the first version, the way
an owner would answer the "Make it yours" card. Core's own site is not a
reference; the references are other Michelin-starred restaurants.

    cd backend && uv run python ../experiments/core/run_api.py          # first version
    cd backend && uv run python ../experiments/core/run_api.py logo     # follow-up
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
ASSETS = HERE / "assets"
API = os.environ.get("SPARROW_API", "http://localhost:8000")
PID = os.environ.get("CORE_PID", "core-clare-smyth")

BRIEF = dict(
    project_id=PID,
    product_name="Core by Clare Smyth",
    category="Three-Michelin-star fine-dining restaurant — restaurant website",
    offering=(
        "Core by Clare Smyth is an elegant fine-dining restaurant at 92 Kensington Park "
        "Road, London W11 2PN (Notting Hill), emphasising natural, sustainable food: "
        "dishes crafted from the best British produce from dedicated farmers and food "
        "producers. Opened August 2017. Chef-patron Clare Smyth. Accolades: three stars "
        "in the 2021 Michelin Guide, five AA Rosettes, 'Best Gastronomic Experience' in "
        "the Hardens guide 2023, Highest UK Restaurant in La Liste 2022, 'Best "
        "Restaurant' at the GQ Food and Drink Awards, the 'Service Award' at the National "
        "Restaurant Awards; Clare Smyth received the 'World's Best Female Chef' award "
        "from the World's 50 Best Restaurants. The setting focuses on British "
        "craftsmanship — fine bone china, silverware, bespoke tailored suits. "
        "MENUS (the entire table dines from one tasting menu or à la carte): "
        "CORE SEASONS £285, wine pairing £185 — Poached Scottish langoustine (soused "
        "vegetables, English saffron, Courchamps sauce); Portwood Farm kohlrabi "
        "(walnuts, brassica leaves and nutmeg); Cornish brill (smoked mussels, fennel, "
        "confit potato); Scottish cep tartlet (Fenton Farm egg yolk, thyme and toasted "
        "yeast); Rhug Estate venison (smoked chestnut, elderberries, Pontack sauce); "
        "'Clementine fool' (black cardamom and sea buckthorn); Pear and verbena (Poire "
        "Williams sorbet). CORE CLASSICS £275 — Isle of Harris scallop tartare (sea "
        "vegetable consommé); 'Potato and roe' (dulse beurre blanc, herring and trout "
        "roe); Cornish sea bass (cockles, clams, coastal herbs and lovage); 'Lamb carrot' "
        "(braised lamb, sheep's milk yoghurt); Roast Devon duck (cherry, beetroot and "
        "wild rose); 'Core apple' (toffee, Somerset cider brandy); 'Core-teser' "
        "(chocolate, malt, hazelnut). À LA CARTE lunch £215, dinner £245 — includes "
        "Lobster and spelt (Fenland celery, caviar and Selim pepper, £25 supplement), "
        "'Notting Hill forest' (chestnut, prune and pine), Lemonade parfait (honey and "
        "yoghurt). Produce named: Isle of Harris scallops, Merrifield Farm duck, "
        "Herdwick lamb, Porthilly oysters. WINE: an extensive, ever-evolving list — "
        "timeless vintages and thrilling newcomers; Master Sommelier Gareth Ferreira, "
        "the first South African to hold the title. THE CHEF'S TABLE: separated from "
        "the kitchen by a sheet of glass, seats up to ten guests, an unparalleled view "
        "of the kitchen at work; booked by phone +44 20 3937 5086 or "
        "info@claresmyth.com. Whiskey & Seaweed is the bar at Core. HOURS: lunch "
        "Thursday–Saturday 12:00–14:15; dinner Tuesday–Saturday 18:30–21:45. CONTACT: "
        "private events and general enquiries info@claresmyth.com; press and commercial "
        "contact@claresmyth.com. Gift vouchers and a Core bookshop (the Core cookbook) "
        "exist. Clare Smyth's own words, quotable verbatim: \"My style of cuisine is "
        "very much centred on using the best of British produce, but also trying to "
        "evoke emotion and nostalgia in the diners.\" / \"We must be connected to our "
        "food. It must create an emotion, a memory, warmth, hospitality, generosity.\" "
        "/ \"Ultimate luxury is when people feel comfortable and relaxed, so they can "
        "get the most out of the experience. I want people to feel at home\" / "
        "\"I believe in doing the ordinary extraordinarily well.\""),
    audience=(
        "Diners planning a special occasion in London, food travellers who follow the "
        "Michelin Guide and the 50 Best lists, and hosts of private events — people "
        "deciding whether, and when, to book."),
    tone=(
        "Warm, quiet and assured — British craftsmanship and generosity rather than "
        "spectacle. Let the food and the room speak; restrained words, generous space."),
    primary_action="Reserve a table",
    secondary_action="See the menus",
    constraints=[
        "use only the facts, dishes, prices, hours, people, awards and quotes in the "
        "brief — do not invent any other dish, price, award, review, press quote, "
        "number or person",
        "every photograph is the restaurant's own; do not generate pictures of food, "
        "the dining room or people",
        "Reserve a table links to https://corebyclaresmyth.com/reservations/",
        "the brand colours come from Core's own identity: white and warm ivory grounds "
        "with copper accents, dark charcoal text",
    ],
    urls=["https://www.alinearestaurant.com/", "https://www.ynyshir.co.uk/",
          "https://www.indianaccent.com/"],
)

# The restaurant's own photographs, captioned the way an owner would say them.
PHOTOS = [
    ("COREbyClareSmyth-22.jpg", "The main dining room at Core: round tables laid with white linen, a curved green-velvet banquette, tall seasonal flower arrangements and brass wall lights"),
    ("COREbyClareSmyth-24.jpg", "The dining room looking through to the kitchen pass, burr-wood shelving lit warm on the left"),
    ("COREbyClareSmyth-45b.jpg", "The dining room's centrepiece — a sculpted burr-walnut service station stacked like plates, tables around it"),
    ("COREbyClareSmyth-46b.jpg", "The Chef's Table: one long dark-wood table for up to ten guests, set for dinner, beside the kitchen"),
    ("COREbyClareSmyth-49.jpg", "The Chef's Table seen from the end — the long table faces the open stainless-steel kitchen behind a sheet of glass"),
    ("COREbyClareSmyth-42.jpg", "The lit burr-walnut cabinet of glassware and wine in the dining room — craftsmanship detail"),
    ("COREbyClareSmyth-5.jpg", "Interior detail: a brass wall light, copper line drawing on white panelling, and a lit shelf of red cookbooks"),
    ("CORE-cornishturbot-1.jpg", "A Core dish from above: Cornish fish in a clear broth with garden flowers and herbs, on a white plate"),
    ("107-poached-sea-bass_doj_crop-1-1.png", "Cornish sea bass with cockles, clams, coastal herbs and lovage — a Core Classics dish, cut out on transparent background"),
    ("Scallop_1c.png", "Isle of Harris scallop dish, cut out on transparent background — a tall portrait shape"),
    ("Potato_1.png", "'Potato and roe' — Core's signature classic: potato with dulse beurre blanc, herring and trout roe, on white"),
    ("107-rhubarbpainperdu_doj_crop-Nov23.jpg", "A Core dessert — rhubarb with pain perdu and a quenelle of ice cream, on white"),
    ("ClareSmyth_23v2.jpg", "Chef-patron Clare Smyth in chef's whites, plating a dish in the Core kitchen"),
    ("CORE_team02.jpg", "The Core kitchen team at work plating — black and white photograph"),
    ("3Stars_ClareSmyth_copperx.png", "Core's three Michelin stars, drawn in copper — the restaurant's own award mark"),
]
LOGO = "core-ornamented-logo-x2.png"   # dark wordmark with copper flourishes, transparent

T0 = time.time()


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} +{time.time() - T0:6.0f}s  {msg}", flush=True)


def advance(c: httpx.Client) -> None:
    seen: dict[str, float] = {}
    with c.stream("POST", f"/projects/{PID}/advance", timeout=None) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if not line.startswith("data: "):
                continue
            e = json.loads(line[6:])
            k, st = e.get("kind"), e.get("stage")
            if st and st not in seen:
                seen[st] = time.time()
                log(f"── {st} begins")
            if k in ("started", "done", "failed", "awaiting", "blocked", "stopped") \
                    or e.get("cost"):
                log(f"{st} · {k} · {str(e.get('message'))[:220]}"
                    + (f" · ${e['cost']:.3f}" if e.get("cost") else ""))
            if k == "failed":
                raise SystemExit(f"failed: {e.get('message')}")
    stages = list(seen.items())
    for (s, t), nxt in zip(stages, [t for _, t in stages[1:]] + [time.time()]):
        log(f"   {s:<14} {nxt - t:6.0f}s")


def first_version(c: httpx.Client) -> None:
    if c.get(f"/projects/{PID}").status_code == 404:
        c.post("/projects", json=BRIEF).raise_for_status()
        log(f"created {PID} (fast flow)")
        for name, caption in PHOTOS:
            with open(ASSETS / name, "rb") as f:
                r = c.post(f"/projects/{PID}/owner-images", data={"caption": caption, "as_is": "true"},
                           files={"file": (name, f)})
            r.raise_for_status()
            log(f"photo {r.json()['asset_id']} ← {name}")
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
            log("gate:brief → Core by Clare Smyth")
            continue
        (HERE / f"gate-{gate['gate'].split(':')[-1]}.json").write_text(
            json.dumps(gate, indent=2))
        log(f"STOPPED at {gate['gate']} — {gate.get('question', '')[:300]}")
        break
    (HERE / "followups.json").write_text(
        json.dumps(c.get(f"/projects/{PID}/followups").json(), indent=2))
    info = c.get(f"/projects/{PID}").json()
    log(f"spent ${info.get('spent')} · preview http://localhost:3000/projects/{PID}/preview/")


def give_logo(c: httpx.Client) -> None:
    follow = c.get(f"/projects/{PID}/followups").json()
    logo = next((o for o in follow.get("options", []) if o.get("kind") == "logo"), None)
    if logo is None:
        raise SystemExit("no logo question is waiting")
    aid = logo["asset_id"]
    with open(ASSETS / LOGO, "rb") as f:
        c.post(f"/projects/{PID}/assets/{aid}", files={"file": (LOGO, f)}).raise_for_status()
    log(f"logo posted to {aid}; answering the follow-up")
    with c.stream("POST", f"/projects/{PID}/followups",
                  json={"assets": {aid: "upload"}, "content": {}}, timeout=None) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line.startswith("data: "):
                e = json.loads(line[6:])
                if e.get("kind") in ("done", "error", "reverted"):
                    log(f"{e.get('kind')} · {str(e.get('reply') or e.get('text'))[:400]}")


def main() -> None:
    with httpx.Client(base_url=API, timeout=120) as c:
        give_logo(c) if sys.argv[1:] == ["logo"] else first_version(c)


if __name__ == "__main__":
    sys.exit(main())

"""Provider abstraction.

Agents ask for a capability tier, never for a model name. Which model backs a
tier is configuration, so switching providers is an env var rather than a
refactor — and so a benchmark result can move one agent to a different tier
without touching its code.

Model ids verified against the live account, 2026-08-22.
"""

from __future__ import annotations

import contextvars
import os
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


# Every model call gets a wall-clock ceiling and bounded retries.
#
# Neither existed. Measured on the meridian-engine run: a request to the Azure
# gateway opened at 19:41:46, never returned, and the backend sat on the socket
# for 2h17m — 47 seconds of CPU across three and a half hours, three leaked
# CLOSE-WAIT sockets beside it, and a run that looked alive the whole time
# because the SSE stream was still connected. The gateway itself was healthy;
# one request wedged and nothing was watching it.
#
# 300s is well past the slowest legitimate call observed (a 116s image, a 45s
# fixer) and far short of a stall nobody notices.
CALL_TIMEOUT = float(os.environ.get("SPARROW_CALL_TIMEOUT", "300"))
CALL_RETRIES = int(os.environ.get("SPARROW_CALL_RETRIES", "2"))

# A stalled request is not a slow one. Measured on b2b-tracewell: of 34 model
# calls before BUILD, five sat for 137-377 s and the other 29 took 3-15 s.
# Each stall ran to CALL_TIMEOUT and its retry answered in seconds — 24 of the
# 34 minutes of groundwork were spent waiting on requests that had stopped.
# A flat shorter timeout would cut real work off: across 2,960 logged calls the
# design director routinely takes 60-200 s. So a call that has not answered by
# the time its kind normally would gets a duplicate, and the first answer wins.
# Stalls are ~1% of calls, so the duplicate's cost is rare. Design director, 153
# logged calls: median 65 s, p90 106 s, p95 124 s — at 120 s about 7% are
# duplicated (~$0.25 each, ~$0.05 a run) and a stall costs 2 minutes, not 5.
HEDGE_AFTER = float(os.environ.get("SPARROW_HEDGE_AFTER", "75"))
HEDGE_AFTER_BY_AGENT = {"design_director": 120.0, "builder": 120.0, "inspector": 120.0}


def _count_late(futures, late) -> None:
    """Give the losing copies' answers to `late` when they arrive: nobody reads
    them, but they were billed."""
    for f in futures:
        if late is not None:
            f.add_done_callback(lambda f: f.exception() is None and late(f.result()))


def hedged(call, after: float, late=None):
    """Run `call()`; if it has not returned after `after` seconds, run it again
    beside the first and return whichever finishes first. An error from one
    copy is only raised if the other fails too. `late` gets the other's answer."""
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="hedge")
    try:
        first = pool.submit(call)
        done, _ = wait([first], timeout=after)
        if done:
            return first.result()
        second = pool.submit(call)
        pending = {first, second}
        error: BaseException | None = None
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for f in done:
                if f.exception() is None:
                    _count_late({first, second} - {f}, late)
                    return f.result()
                error = f.exception()
        raise error  # type: ignore[misc]
    finally:
        # The losing copy is left to finish on its own thread; waiting for it
        # would give back exactly the time the hedge saved.
        pool.shutdown(wait=False)


# The backup route: VoiceOwl's hosted ElevenLabs adapter serves the same model
# names as Azure, so a call answered there is the same model on another road.
# Text-only: the hosted adapter runs with images off and tells the model it
# cannot see them, and a vision step (reader, inspector) answering blind is
# worse than one that waits. A call switches when Azure errors, refuses
# (429/403 are what an exhausted budget most likely looks like) or has not
# answered by the time its kind normally would — the same moment `hedged`
# used to send a second copy to Azure; the copy now goes to ElevenLabs credits
# instead. The backup has its own time limit and rest period: on 2026-12-11 its
# origin went down and every call to it hung instead of failing. See gateway.py
# for the build agent's side of the same route.
BACKUP_BASE = os.environ.get("BACKUP_LLM_BASE_URL", "https://hawk.voiceowl.ai/mcp-elevenlabs/v1")
BACKUP_HOLD = float(os.environ.get("BACKUP_HOLD", "300"))
BACKUP_REST = float(os.environ.get("BACKUP_REST", "300"))
BACKUP_TIMEOUT = float(os.environ.get("BACKUP_TIMEOUT", "120"))
SWITCH_STATUSES = {401, 402, 403, 429}
_backup = {"until": 0.0, "rest": 0.0, "client": None}


def backup_client():
    import time as _time

    if (os.environ.get("BACKUP_LLM") or "on").lower() == "off":
        return None
    if _time.time() < _backup["rest"]:
        return None
    if _backup["client"] is None:
        from sparrow import vault
        if vault.url():
            import httpx
            from openai import OpenAI
            _backup["client"] = OpenAI(
                base_url=f"{vault.url()}/text", api_key="held-by-the-vault", max_retries=0,
                http_client=httpx.Client(auth=vault.Auth(), timeout=BACKUP_TIMEOUT))
            return _backup["client"]
        key = os.environ.get("ELEVENLABS_API_KEY") or os.environ.get("elevenlabs")
        if not key:
            return None
        from openai import OpenAI
        _backup["client"] = OpenAI(base_url=BACKUP_BASE, api_key=key,
                                   timeout=BACKUP_TIMEOUT, max_retries=0)
    return _backup["client"]


def switchable(e: BaseException) -> bool:
    """A failure another route might not have — not a bad request."""
    try:
        import openai
    except ImportError:  # pragma: no cover
        openai = None
    if openai is not None:
        if isinstance(e, openai.APIConnectionError):     # includes timeouts
            return True
        if isinstance(e, openai.APIStatusError):
            return e.status_code >= 500 or e.status_code in SWITCH_STATUSES
    return isinstance(e, (TimeoutError, ConnectionError))


def with_backup(primary, backup, after: float, late=None):
    """Run `primary`; switch to `backup` when it fails in a way another route
    might not, or has not answered after `after` seconds. Returns (result,
    route). The primary is never cancelled — it was already sent — and the
    first answer wins; `late` gets the primary's if it comes second (the
    backup is not billed in dollars). After the primary fails or stalls, the backup is tried
    FIRST for BACKUP_HOLD seconds; after the backup fails it rests BACKUP_REST."""
    import logging
    import time as _time
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    log = logging.getLogger("sparrow.backup")

    def rest_backup(e: BaseException) -> None:
        _backup["rest"] = _time.time() + BACKUP_REST
        log.warning("backup failed (%s); resting it %.0fs", type(e).__name__, BACKUP_REST)

    if _time.time() < _backup["until"]:
        try:
            return backup(), "backup"
        except Exception as e:
            rest_backup(e)
            return hedged(primary, after, late), "primary"

    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="backup")
    try:
        first = pool.submit(primary)
        done, _ = wait([first], timeout=after)
        if done:
            if first.exception() is None:
                return first.result(), "primary"
            if not switchable(first.exception()):
                raise first.exception()  # type: ignore[misc]
        _backup["until"] = _time.time() + BACKUP_HOLD
        log.warning("primary %s; trying backup",
                    "failed: " + type(first.exception()).__name__ if done else f"silent {after:.0f}s")
        second = pool.submit(backup)
        futures = {second: "backup"} if done else {first: "primary", second: "backup"}
        pending, error = set(futures), first.exception() if done else None
        while pending:
            fin, pending = wait(pending, return_when=FIRST_COMPLETED)
            for f in fin:
                if f.exception() is None:
                    _count_late({first} - {f}, late)
                    return f.result(), futures[f]
                if futures[f] == "backup":
                    rest_backup(f.exception())
                error = f.exception()
        raise error  # type: ignore[misc]
    finally:
        pool.shutdown(wait=False)


# Vision models downscale every image to ~1568px on the long edge before they
# read it, so anything larger is bytes the model never sees. Measured on
# mananshooter: two dayz.com video frames were 12-13 MB PNGs each, compose sent
# ~52 MB of base64 and the gateway refused it with 413 before any model ran.
IMAGE_EDGE = 1568


def fit_image(b64: str) -> tuple[str, str]:
    """Shrink one base64 image to what the model will actually read.

    Returns (media type, base64). Re-encoded as JPEG once it has to be touched:
    a photographic band re-saved as PNG at 1568px is still several MB, and every
    caller already treats these as pictures to look at, not pixels to diff.
    Small images pass through untouched as PNG, so nothing that already worked
    changes.
    """
    import base64
    import io

    raw = base64.b64decode(b64)
    if len(raw) <= 1_500_000:
        return "image/png", b64
    from PIL import Image

    from sparrow.memory import one_picture

    with one_picture, Image.open(io.BytesIO(raw)) as im:
        im = im.convert("RGB")
        im.thumbnail((IMAGE_EDGE, IMAGE_EDGE), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85, optimize=True)
    return "image/jpeg", base64.b64encode(buf.getvalue()).decode()


class Tier(StrEnum):
    """What an agent needs, not what it runs on.

    CHEAP — routing, classification, structured extraction. No judgement.
    MID   — interviewing, content, inspection. Judgement, bounded scope.
    TOP   — design direction, building, whole-page review. The output ceiling.
    """

    CHEAP = "cheap"
    MID = "mid"
    TOP = "top"


MODELS: dict[str, dict[Tier, str]] = {
    "anthropic": {
        Tier.CHEAP: "claude-haiku-4-5-20251001",
        Tier.MID: "claude-sonnet-5",
        Tier.TOP: "claude-opus-5",
    },
    "openai": {
        Tier.CHEAP: "gpt-5.6-luna",
        Tier.MID: "gpt-5.6-terra",
        Tier.TOP: "gpt-5.6-sol",
    },
    # The VoiceOwl APIM gateway serves four deployments and no others; asking for
    # anything else returns 400 with the allowlist in the message. gpt-5.6-sol is
    # not among them, so TOP lands on terra — the newest generation exposed, and
    # the fastest of the four on both text (4.3s) and vision (3.3s), measured
    # 2026-09-02. There is no /models endpoint published: the 400 body IS the
    # catalogue, so re-read it rather than trusting this table when calls fail.
    # One model for all three tiers, deliberately. The tiers still exist and
    # still mean what they meant — an agent asks for what it needs, and the
    # mapping is what decides which model answers. Pointing all three at terra
    # says only that on this gateway there is no cheaper model worth the damage:
    # the blueprinter ran on the cheap tier and answered "no imagery" for eight
    # of nine sections, and everything downstream — a design director and a
    # builder both on better models — inherited that and could not undo it. A
    # weak agent upstream is not a saving.
    #
    # 2026-11-26: moved to the non-prod South India gateway, which serves
    # gpt-5.4, gpt-5.4-mini, gpt-6.1-terra, gpt-6-astra, gpt-6.1-sol and
    # gpt-6-luna (all six answered a probe). sol is finally on offer, so TOP is
    # sol. CHEAP and MID stay on terra rather than mini or luna, for the reason
    # above: a weak agent upstream is not a saving.
    "azure": {
        Tier.CHEAP: "gpt-6.1-terra",
        Tier.MID: "gpt-6.1-terra",
        Tier.TOP: "gpt-6.1-sol",
    },
}

# $ per million tokens (input, output), for the cost ledger. 2026-08-22.
PRICES: dict[str, dict[Tier, tuple[float, float]]] = {
    "anthropic": {Tier.CHEAP: (0.20, 1.20), Tier.MID: (3.00, 15.00), Tier.TOP: (5.00, 25.00)},
    "openai": {Tier.CHEAP: (0.20, 1.20), Tier.MID: (2.00, 12.00), Tier.TOP: (5.00, 30.00)},
    # UNVERIFIED — the gateway bills internally and publishes no rate card, so
    # these mirror the openai line to keep the ledger arithmetic working. Treat
    # any azure cost figure as an order of magnitude, not an invoice.
    # Same model on every tier, so the same rate on every tier — a ledger that
    # bills CHEAP at a tenth of TOP while both run terra is not an estimate, it
    # is a wrong number that looks like one.
    "azure": {Tier.CHEAP: (5.00, 30.00), Tier.MID: (5.00, 30.00), Tier.TOP: (5.00, 30.00)},
}


# Cached input is discounted. OpenAI bills cache reads at 10% of input; Anthropic
# bills reads at 10% and writes at 125%. Both are worth designing prompts around:
# put everything stable first, everything variable last.
CACHE_READ_RATE = 0.10
CACHE_WRITE_RATE = {"openai": 1.00, "anthropic": 1.25}


@dataclass
class Completion:
    text: str
    model: str
    input_tokens: int          # uncached input only
    output_tokens: int
    cached_tokens: int = 0     # read from cache, billed at CACHE_READ_RATE
    cache_written: int = 0     # written to cache this call (Anthropic only)

    @property
    def total_input(self) -> int:
        return self.input_tokens + self.cached_tokens

    @property
    def cache_hit_rate(self) -> float:
        t = self.total_input
        return self.cached_tokens / t if t else 0.0

    def cost(self, provider: str, tier: Tier) -> float:
        if self.model.startswith("backup:"):
            return 0.0      # ElevenLabs credits, not dollars at Azure's rate
        pin, pout = PRICES[provider][tier]
        return (
            self.input_tokens / 1e6 * pin
            + self.cached_tokens / 1e6 * pin * CACHE_READ_RATE
            + self.cache_written / 1e6 * pin * CACHE_WRITE_RATE.get(provider, 1.0)
            + self.output_tokens / 1e6 * pout
        )

    def uncached_cost(self, provider: str, tier: Tier) -> float:
        """What this call would have cost with no caching — for the ledger."""
        pin, pout = PRICES[provider][tier]
        return self.total_input / 1e6 * pin + self.output_tokens / 1e6 * pout


class Provider(Protocol):
    name: str

    def complete(
        self, *, tier: Tier, system: str, user: str, max_tokens: int,
        images: list[str] | None = None, cache: bool = True,
    ) -> Completion: ...


def _timed(fn):
    """Wrap a provider's complete() so no call can escape being recorded.

    Deliberately here rather than in Agent.call: this is the single choke point
    every model call passes through, including ones made directly by curator and
    the ranking helpers, which do not go through an Agent at all.
    """
    import functools
    import time as _time

    @functools.wraps(fn)
    def inner(self, *, tier, system, user, max_tokens, images=None, cache=True, **kw):
        from sparrow import telemetry

        agent = getattr(self, "_agent_name", "?")
        t0 = _time.perf_counter()
        try:
            c = fn(self, tier=tier, system=system, user=user, max_tokens=max_tokens,
                   images=images, cache=cache, **kw)
        except Exception as e:
            telemetry.log_llm(
                agent=agent, provider=self.name, tier=str(tier),
                model=MODELS[self.name][tier], system=system, user=user, text="",
                input_tokens=0, cached_tokens=0, output_tokens=0, cost=0.0,
                duration_ms=int((_time.perf_counter() - t0) * 1000),
                images=len(images or []), error=f"{type(e).__name__}: {e}",
            )
            raise
        telemetry.log_llm(
            agent=agent, provider=self.name, tier=str(tier), model=c.model,
            system=system, user=user, text=c.text,
            input_tokens=c.input_tokens, cached_tokens=c.cached_tokens,
            output_tokens=c.output_tokens, cost=c.cost(self.name, tier),
            duration_ms=int((_time.perf_counter() - t0) * 1000),
            images=len(images or []),
        )
        return c

    return inner


class AnthropicProvider:
    name = "anthropic"
    _agent_name = "?"

    def __init__(self) -> None:
        from anthropic import Anthropic

        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise RuntimeError("ANTHROPIC_API_KEY is not set")
        self.client = Anthropic(timeout=CALL_TIMEOUT, max_retries=CALL_RETRIES)

    @_timed
    def complete(
        self, *, tier: Tier, system: str, user: str, max_tokens: int,
        images: list[str] | None = None, cache: bool = True,
    ) -> Completion:
        model = MODELS[self.name][tier]
        # Anthropic caches explicitly. The system block is identical across every
        # call an agent makes, so it is the natural breakpoint.
        sys_block: list[dict] = [{"type": "text", "text": system}]
        if cache:
            sys_block[0]["cache_control"] = {"type": "ephemeral"}

        content: list[dict] = []
        for b64 in images or []:
            mime, data = fit_image(b64)
            content.append({
                "type": "image",
                "source": {"type": "base64", "media_type": mime, "data": data},
            })
        content.append({"type": "text", "text": user})

        m = self.client.messages.create(
            model=model, max_tokens=max_tokens, system=sys_block,
            messages=[{"role": "user", "content": content}],
        )
        text = "".join(b.text for b in m.content if b.type == "text")
        u = m.usage
        return Completion(
            text, model, u.input_tokens, u.output_tokens,
            cached_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
            cache_written=getattr(u, "cache_creation_input_tokens", 0) or 0,
        )


class OpenAIProvider:
    name = "openai"
    _agent_name = "?"
    has_backup = False      # the backup serves the azure catalogue's names

    def __init__(self) -> None:
        from openai import OpenAI

        if not os.environ.get("OPENAI_API_KEY"):
            raise RuntimeError("OPENAI_API_KEY is not set")
        self.client = OpenAI(timeout=CALL_TIMEOUT, max_retries=CALL_RETRIES)

    @_timed
    def complete(
        self, *, tier: Tier, system: str, user: str, max_tokens: int,
        images: list[str] | None = None, cache: bool = True,
    ) -> Completion:
        model = MODELS[self.name][tier]
        # OpenAI caches automatically on exact prefix match above ~1024 tokens —
        # there is nothing to opt into, but prompt ORDER decides whether it hits.
        content: list[dict] = [{"type": "text", "text": user}]
        for b64 in images or []:
            mime, data = fit_image(b64)
            content.append({
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{data}"},
            })

        # The gpt-5.x and gpt-6.x lines take max_completion_tokens and reject temperature.
        after = HEDGE_AFTER_BY_AGENT.get(getattr(self, "_agent_name", ""), HEDGE_AFTER)
        def create(client):
            return client.chat.completions.create(
                model=model,
                max_completion_tokens=max_tokens,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": content},
                ],
            )

        def completion(r, model: str) -> Completion:
            u = r.usage
            cached = 0
            if u and getattr(u, "prompt_tokens_details", None):
                cached = getattr(u.prompt_tokens_details, "cached_tokens", 0) or 0
            return Completion(
                r.choices[0].message.content or "",
                model,
                (u.prompt_tokens - cached) if u else 0,
                u.completion_tokens if u else 0,
                cached_tokens=cached,
            )

        # The project and the user the call is for, kept for a copy that
        # answers after this function has returned.
        context, t0 = contextvars.copy_context(), time.perf_counter()

        def late(r) -> None:
            from sparrow import telemetry
            c = completion(r, model)
            context.run(lambda: telemetry.log_llm(
                agent=f"{getattr(self, '_agent_name', '?')} (unused copy)", provider=self.name,
                tier=str(tier), model=c.model, system=system, user=user, text="",
                input_tokens=c.input_tokens, cached_tokens=c.cached_tokens,
                output_tokens=c.output_tokens, cost=c.cost(self.name, tier),
                duration_ms=int((time.perf_counter() - t0) * 1000), images=len(images or [])))

        backup = backup_client() if (self.has_backup and not images) else None
        route, empty = "primary", []

        def primary():
            # Noted here: with a backup, the error that comes out is the backup's.
            from sparrow import limits
            try:
                return create(self.client)
            except Exception as e:
                if limits.no_money(getattr(e, "status_code", 0) or 0, str(e)):
                    empty.append(e)
                raise
        try:
            if backup is None:
                r = hedged(primary, after, late)
            else:
                r, route = with_backup(primary, lambda: create(backup), after, late)
        except Exception as e:
            from sparrow import limits
            if empty:
                limits.ran_out()
                raise limits.AILimitReached() from e
            raise
        return completion(r, f"backup:{model}" if route == "backup" else model)


def azure_base() -> str:
    """The APIM gateway's OpenAI-compatible base URL, from AZURE_APIM_BASE_URL.

    No default: the address was a company gateway hard-coded in a public repo.
    """
    base = os.environ.get("AZURE_APIM_BASE_URL", "").strip()
    if not base:
        raise RuntimeError("AZURE_APIM_BASE_URL is not set (see backend/.env.example)")
    return base


def azure_headers(key: str) -> dict[str, str]:
    """The subscription key under both header names APIM instances use.

    The original gateway was configured for `api-key`; the South India one
    takes only APIM's default, `Ocp-Apim-Subscription-Key`, and answers 401 to
    the other. Each ignores the header it does not read, so sending both works
    on either and a gateway move is a base-URL change, not a code change.
    """
    return {"api-key": key, "Ocp-Apim-Subscription-Key": key}


class AzureAPIMProvider(OpenAIProvider):
    """The same wire format as OpenAI, behind VoiceOwl's API Management gateway.

    Two differences, both of which produce a 401 that reads like a bad key when
    you get them wrong. The gateway authenticates on a subscription-key HEADER
    (see `azure_headers`), not a bearer token: send Authorization instead and APIM answers "missing
    subscription key" — it never looks at the value. And the subscription key is
    32 hex characters; a UUID from the portal's Subscriptions blade is the
    subscription *id* and authenticates as nothing.

    Past auth, the surface is narrower than OpenAI's. `GET /v1/models` is not
    published (404 with a valid key), so the catalogue lives in MODELS above and
    is confirmed only by the 400 an unknown model name returns.
    """

    name = "azure"
    has_backup = True

    def __init__(self) -> None:
        from openai import OpenAI

        key = os.environ.get("AZURE_APIM_KEY")
        if not key:
            raise RuntimeError("AZURE_APIM_KEY is not set")
        base = azure_base()
        # api_key is required by the SDK constructor and ignored by the gateway,
        # which reads the header below. Sending the real key in both is harmless
        # and means a misconfigured base_url fails loudly rather than leaking it
        # to whatever host was substituted.
        self.client = OpenAI(base_url=base, api_key=key,
                             default_headers=azure_headers(key),
                             timeout=CALL_TIMEOUT, max_retries=CALL_RETRIES)


def get_provider(name: str | None = None) -> Provider:
    name = (name or os.environ.get("SPARROW_PROVIDER") or "openai").lower()
    if name == "anthropic":
        return AnthropicProvider()
    if name == "openai":
        return OpenAIProvider()
    if name == "azure":
        return AzureAPIMProvider()
    raise ValueError(
        f"unknown provider {name!r}; expected 'openai', 'anthropic' or 'azure'"
    )

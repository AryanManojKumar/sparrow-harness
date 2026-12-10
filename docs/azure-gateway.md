# VoiceOwl Azure API Gateway — endpoints and how the harness uses it

Probed live on 2026-11-23. Every statement marked **(probed)** was checked
against the gateway that day. Everything else is read from the code.
The gateway publishes no catalogue, so when calls start failing, probe it again
rather than trusting this page.

> **Update 2026-11-26 — the harness moved to a different gateway.** VoiceOwl's
> production gateway (below) began failing every model call with APIM `500`s.
> The harness now uses the **non-prod South India** instance:
>
> | | Now |
> |---|---|
> | Base URL | `https://voiceowl-non-prod-ai-apim-gateway-southindia.azure-api.net/southindia/openai/v1` |
> | Auth header | `Ocp-Apim-Subscription-Key` (`api-key` gets a 401 here). `azure_headers()` sends both names, so either gateway works. |
> | Models served | `gpt-5.4`, `gpt-5.4-mini`, `gpt-6.1-terra`, `gpt-6-astra`, `gpt-6.1-sol`, `gpt-6-luna` |
> | Harness tiers | TOP → `gpt-6.1-sol`; MID and CHEAP → `gpt-6.1-terra` |
> | Rules | Same as below: no `temperature`, token limit ≥ 16. `normalize()` handles both for `gpt-5*` and `gpt-6*`. Streaming is real (first chunk in about 2 s). |
> | Differences | No model-list 400 here: a request without a model gets `{"error":"You are not allowed to use this model"}`. |
>
> The rest of this page describes the original gateway and still holds for how
> requests are shaped, sent and received.

---

## 1. What the gateway is

```
 harness (Python, openai SDK)                    Azure
 ─────────────────────────────    HTTPS    ┌─────────────────────────────┐
 AzureAPIMProvider  ─────────────────────► │ Azure API Management (APIM) │
 sparrow.gateway (studio proxy) ─────────► │  voiceowl-ai-apim-gateway   │
                                           └──────────────┬──────────────┘
                                                          │ checks api-key
                                                          ▼
                                           ┌─────────────────────────────┐
                                           │ Express proxy (Node)        │  X-Powered-By: Express
                                           │  - model allowlist          │
                                           │  - chat → Responses adapter │
                                           └──────────────┬──────────────┘
                                                          ▼
                                                 Azure OpenAI (Responses API)
```

| Thing | Value |
|---|---|
| Host | `https://voiceowl-ai-apim-gateway.azure-api.net` |
| Base URL | `https://voiceowl-ai-apim-gateway.azure-api.net/openai/v1` |
| Wire format | OpenAI-compatible (`/chat/completions`, `/responses`) |
| Auth | `api-key: <subscription key>` header |
| Key env var | `AZURE_APIM_KEY` in `backend/.env` |
| Base URL override | `AZURE_APIM_BASE_URL` (optional; the default is in `providers.py`) |
| Provider switch | `SPARROW_PROVIDER=azure` |

The gateway has three layers. Knowing which one produced an error tells you
where to look:

1. **APIM** checks the subscription key. Its errors look like
   `{ "statusCode": 401, "message": "..." }`.
2. **The Express proxy** enforces the model allowlist and converts chat
   requests into Responses API calls. Its errors look like `{"error": "..."}` or
   `{"error": {"message": "Azure responded with 400: ...", "type": "upstream_error"}}`
   with HTTP **502**.
3. **Azure OpenAI** is the model itself. Its errors arrive *inside* the
   proxy's 502, quoted in `message`.

Response ids start with `resp_` even on `/chat/completions`. That is the sign
that the proxy translates chat into the Responses API, and it explains the
minimum token limit in §4.

---

## 2. Endpoints

All paths are relative to the host. **(probed)**

### Available

| Method | Path | Status | Notes |
|---|---|---|---|
| POST | `/openai/v1/chat/completions` | ✅ 200 | Text and image input. Streaming (SSE) works, including `stream_options.include_usage`. **This is the only endpoint the harness uses.** |
| POST | `/openai/v1/responses` | ✅ 200 | The native Responses API. Works, but nothing in the harness calls it. |

### Not available (404 `Resource not found`)

| Method | Path |
|---|---|
| GET | `/openai/v1/models` — no model listing; see §3 for how to discover models |
| POST | `/openai/v1/completions` (legacy) |
| POST | `/openai/v1/embeddings` |
| POST | `/openai/v1/images/generations`, `/openai/v1/images/edits` |
| POST | `/openai/v1/audio/speech`, `/openai/v1/audio/transcriptions` |
| POST | `/openai/v1/moderations` |
| GET | `/openai/v1/files`, `/openai/v1/batches`, `/openai/v1/assistants` |
| POST | `/openai/deployments/{name}/chat/completions?api-version=…` (classic Azure-style path) |
| GET | `/`, `/openai`, `/openai/v1` |

The harness gets images from KIE.ai and ElevenLabs, not from this gateway, so
this gateway is used for text and vision only.

---

## 3. Models

The gateway serves exactly four models. **(probed)** Ask for anything else and
you get the list back:

```
400 {"error":"Only gpt-5.4, gpt-5.4-mini, gpt-5.6-terra and gpt-5.6-luna are allowed"}
```

That 400 is the **only catalogue** the gateway has. To re-check it at no cost,
send any request with `{}` as the body (no model given):

```bash
curl -s https://voiceowl-ai-apim-gateway.azure-api.net/openai/v1/chat/completions \
  -H "api-key: $AZURE_APIM_KEY" -H "Content-Type: application/json" -d '{}'
```

The harness never names a model directly. Agents ask for a **tier**, and
`MODELS["azure"]` in `backend/src/sparrow/providers.py` maps every tier to the
same model:

| Tier | Used for | Model |
|---|---|---|
| CHEAP | routing, classification, extraction | `gpt-5.6-terra` |
| MID | interviewing, content, inspection | `gpt-5.6-terra` |
| TOP | design direction, building, page review | `gpt-5.6-terra` |

This is deliberate. A cheap model upstream degraded everything downstream
(the reasoning is in the comment above `MODELS`). `gpt-5.6-sol` is not
offered by this gateway.

---

## 4. Request rules and quirks

| Rule | What happens if you break it | Where the harness handles it |
|---|---|---|
| Send the key in the `api-key` header. `Authorization: Bearer` is ignored. | `401 missing subscription key` **(probed)** | `AzureAPIMProvider` sets `default_headers={"api-key": key}` |
| The key is the 32-hex-character **Primary key** from the APIM Subscriptions blade, not the subscription UUID | `401 invalid subscription key` **(probed)** | `.env.example` comment |
| Use `max_completion_tokens`, not `max_tokens` | gpt-5 models reject `max_tokens` | `OpenAIProvider.complete` sends `max_completion_tokens`; the studio proxy renames it in `normalize()` |
| The token limit must be **≥ 16** | `502 upstream_error … 'max_output_tokens' … Expected a value >= 16, but got 1` **(probed)** | `normalize()` raises it to 16 (fixed 2026-11-26) |
| No `temperature` | `502 upstream_error … 'temperature' is not supported with this model` **(probed)** | The provider never sends it; the studio proxy strips it in `normalize()` |
| Images at most ~1568 px on the long edge | Oversized base64 payloads get `413` before any model runs | `fit_image()` shrinks large images to JPEG at 1568 px |
| No usable prompt caching | Every input token is billed in full | Noted in prompts and the cost ledger |

### Status codes at a glance

| Code | Meaning on this gateway |
|---|---|
| 200 | OK |
| 400 `{"error":"Only … are allowed"}` | Model name not on the allowlist (also returned when `model` is missing) |
| 401 | Key missing, sent as Bearer, or wrong |
| 404 `Resource not found` | That endpoint is not exposed (§2) |
| 411 | POST with no body and no `Content-Length` |
| 413 | Payload too large (usually images) |
| 502 `upstream_error` | Azure rejected the request; the real reason is quoted in `message` |
| 429 / 403 (not yet seen) | What running out of quota or credit would most likely look like. There is no balance endpoint. |

---

## 5. How the harness sends and receives requests

There are two paths. Both end at the same `/chat/completions` URL with the
same key.

### Path A — pipeline agents (direct)

Used by every agent in the pipeline: librarian, scout, design director,
content, builder, inspector, curator, and so on.

```
Agent.call()
  └─ get_provider()                         providers.py   SPARROW_PROVIDER=azure → AzureAPIMProvider
       └─ AzureAPIMProvider.complete()      (inherits OpenAIProvider.complete)
            ├─ model   = MODELS["azure"][tier]           → "gpt-5.6-terra"
            ├─ images  → fit_image() → data: URLs in the user message
            ├─ hedged(...)                               duplicate the call if it stalls (§6)
            │    └─ openai.OpenAI(base_url=<gateway>, default_headers={"api-key": key})
            │         .chat.completions.create(model, max_completion_tokens, messages)
            ├─ ← choices[0].message.content, usage
            └─ Completion(text, model, input_tokens, output_tokens, cached_tokens)
  └─ @_timed → telemetry.log_llm(...)        every call logged with tokens, cost, duration, errors
```

The request it sends:

```json
POST /openai/v1/chat/completions
api-key: <AZURE_APIM_KEY>

{
  "model": "gpt-5.6-terra",
  "max_completion_tokens": 8000,
  "messages": [
    {"role": "system", "content": "<agent system prompt>"},
    {"role": "user", "content": [
      {"type": "text", "text": "<task>"},
      {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,..."}}
    ]}
  ]
}
```

The response it reads (not streamed):

```json
{
  "id": "resp_…",
  "object": "chat.completion",
  "model": "gpt-5.6-terra",
  "choices": [{"index": 0, "message": {"role": "assistant", "content": "…"}, "finish_reason": "stop"}],
  "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
}
```

### Path B — the studio agent (through `sparrow.gateway`)

The studio agent runs inside the workshop jail (the DeepSeek Harness runtime)
and must **never hold the Azure key**. So it talks to the harness's own small
gateway, and that gateway swaps credentials on the way out.

```
studio agent (jail)
  │  POST http://127.0.0.1:8001/llm/v1/chat/completions
  │  Authorization: Bearer stu.<project>.<expiry>.<caps>.<sig>     ← project-bound, 12 h, HMAC-signed
  │  {"model": "studio", "stream": true, ...}
  ▼
sparrow.gateway  (uvicorn sparrow.gateway:app --port 8001)
  ├─ Tokens.check()          valid, unexpired token? → project id   (else 401)
  ├─ model must be "studio"                                          (else 400)
  ├─ upstream()              SPARROW_PROVIDER=azure → gateway base URL + {"api-key": AZURE_APIM_KEY}
  ├─ normalize()             model → gpt-5.6-terra; max_tokens → max_completion_tokens; drop temperature
  ├─ stream: add stream_options.include_usage
  ├─ POST <gateway>/chat/completions
  ├─ upstream status ≥ 400 → the error body is passed back unchanged (same status code)
  └─ relay the bytes back as they arrive; at the end, read `usage` and record_usage()
       → logs/gateway-usage.jsonl   {ts, pid, model, input, cached, output, cost}
```

How it is wired:

| Piece | File |
|---|---|
| Runtime provider config (`baseURL`, `apiKeyEnv: STUDIO_LLM_TOKEN`, model `studio`, 400k context, 64k max tokens, 120 s stream-idle timeout) | `backend/src/sparrow/workshop/studio.py` (`PATCH`) |
| URL the jail uses (`WORKSHOP_LLM_URL`, default `http://127.0.0.1:8001/llm/v1`) | `backend/src/sparrow/workshop/config.py` |
| Token minting (`GATEWAY_SECRET`, shared by the office and the gateway) | `gateway.Tokens`, called from `api.py` and `agent_build.py` |
| Usage for a turn | `gateway.usage_since(pid, t0)` |

The same process also serves `POST /mcp`, an MCP server with one tool,
`generate_asset`. It uses the same studio token, and its caps are signed into
the token. That tool calls ElevenLabs, not Azure. `GET /health` returns
`{"ok": true}`.

Streamed responses look like this **(probed)**:

```
data: {"id":"resp_…","object":"chat.completion.chunk","choices":[{"delta":{"role":"assistant"}}],"usage":null}
data: {"id":"resp_…","object":"chat.completion.chunk","choices":[{"delta":{"content":"ok"}}],"usage":null}
data: {"id":"resp_…","object":"chat.completion.chunk","choices":[{"delta":{},"finish_reason":"stop"}],"usage":null}
data: {"id":"resp_…","object":"chat.completion.chunk","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}
data: [DONE]
```

---

## 6. Reliability settings

| Setting | Default | What it does |
|---|---|---|
| `SPARROW_CALL_TIMEOUT` | 300 s | Wall-clock ceiling on each call. Added after one request hung for 2 h 17 m. |
| `SPARROW_CALL_RETRIES` | 2 | SDK retries on connection errors and 5xx |
| `SPARROW_HEDGE_AFTER` | 75 s | If a call has not answered by then, send a duplicate and keep whichever answers first |
| `HEDGE_AFTER_BY_AGENT` | 120 s for design_director, builder, inspector | Longer hedge time for agents whose calls are normally slow |
| Studio proxy httpx timeout | 600 s, 20 s connect | `sparrow.gateway._http()` |
| Studio stream idle timeout | 120 s | `streamIdleTimeoutMs` in the runtime patch |

---

## 7. Known issues

- **Token limits below 16 used to fail** (`502 … Expected a value >= 16, but got 1`)
  when the studio runtime sent `max_tokens: 1` during compaction. `normalize()`
  now raises the value to 16. Fixed 2026-11-26.
- **Costs are estimates.** `PRICES["azure"]` copies OpenAI's TOP rate
  ($5 per million input, $30 per million output). The gateway publishes no rate card.
- **There is no balance or quota endpoint.** A request that succeeds is the
  only health check. Billing lives in the Azure portal (Cost Management) or
  with whoever runs the gateway.
- **The code comment on `MODELS["azure"]`** says "four deployments" without
  naming them. The current four are listed in §3.

---

## 8. Quick reference

```bash
# load the key
set -a; . backend/.env; set +a
GW=https://voiceowl-ai-apim-gateway.azure-api.net/openai/v1

# free: list the allowed models (comes back as a 400)
curl -s $GW/chat/completions -H "api-key: $AZURE_APIM_KEY" -H 'Content-Type: application/json' -d '{}'

# about 15 tokens: is the key alive?
curl -s $GW/chat/completions -H "api-key: $AZURE_APIM_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"gpt-5.6-terra","messages":[{"role":"user","content":"Reply with: ok"}],"max_completion_tokens":16}'

# streamed
curl -sN $GW/chat/completions -H "api-key: $AZURE_APIM_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"gpt-5.6-terra","messages":[{"role":"user","content":"hi"}],"max_completion_tokens":16,"stream":true,"stream_options":{"include_usage":true}}'

# Responses API
curl -s $GW/responses -H "api-key: $AZURE_APIM_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"gpt-5.6-terra","input":"hi","max_output_tokens":16}'
```

```python
from openai import OpenAI
import os

client = OpenAI(
    base_url="https://voiceowl-ai-apim-gateway.azure-api.net/openai/v1",
    api_key=os.environ["AZURE_APIM_KEY"],                    # the SDK requires it; the gateway ignores it
    default_headers={"api-key": os.environ["AZURE_APIM_KEY"]},  # this is what authenticates
)
r = client.chat.completions.create(
    model="gpt-5.6-terra",
    max_completion_tokens=500,   # must be >= 16; never send temperature
    messages=[{"role": "user", "content": "Hello"}],
)
print(r.choices[0].message.content)
```

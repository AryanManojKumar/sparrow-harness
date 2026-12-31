# The two Cloudflare Workers

| | `vault/` | `front/` |
|---|---|---|
| Is | the only holder of the ElevenLabs key | what answers on Sparrow's address while its server sleeps |
| Talks to | the office, ElevenLabs (and the backup text route, if set) | visitors, the server, Azure |
| If someone breaks into the server | they can make today's remaining pictures; they cannot read the key | they can keep the server on until the hours run out |
| Off switch | delete `STAMP_SECRET` and `STAMP_SECRET_OLD` (both hold the password): nothing works from that second | `HOURS_DAY` to `0`: it never starts again |

## How a request proves itself

The server and each Worker share a password (one per Worker) that is **never sent**. The
server uses it to compute a stamp over the time, a one-time number, the address and the whole
body. The Worker computes the same stamp and compares. A copied request is refused: the number
was used, or two minutes have passed. A changed one is refused: the stamp no longer fits.
Without the password every address answers 401, whoever knows it.

The vault then accepts only four kinds of request, passes on only the fields it knows, only for
the models listed, and only up to `DAILY_IMAGES` / `DAILY_VIDEOS` / `DAILY_TEXT_CALLS` in any 24
hours. Answers carry no account details.

A guest can be given pictures and sound effects without being given the office's
password: `/guest` is an API with a password and daily numbers (`DAILY_GUEST_…`) of its own, and
opening it in a browser shows how to use it. It is shut unless the
secret `GUEST_PASSWORD` (32 characters or more) is set, and after the time in `GUEST_UNTIL`; `npx wrangler secret delete
GUEST_PASSWORD` shuts it again. The password is sent with each request, unlike the office's.

## First time

You need: a Cloudflare account with two-step login, the domain on it, and the server.

```bash
npx -y pnpm@11.22.0 --dir cloudflare/vault install     # and the same for front
cd cloudflare/vault && npx wrangler login && npx wrangler deploy
npx wrangler secret put ELEVENLABS_API_KEY             # paste it here, nowhere else
cd ../.. && node cloudflare/make-secret.mjs vault azureuser@<server>
```

Use an ElevenLabs key made for this, allowed only what it needs and with a credit limit of its
own. Set `SPARROW_VAULT_URL` to the address `deploy` printed, in the server's `backend/.env`, and
remove `ELEVENLABS_API_KEY` from there.

The front door, once the site works on its address through the Cloudflare Tunnel:

1. Turnstile → Add site → the console's domain. Put the site key in `front/wrangler.jsonc`
   (`TURNSTILE_SITEKEY`) and the other with `npx wrangler secret put TURNSTILE_SECRET`.
2. Uncomment `routes` in `front/wrangler.jsonc` with the real domain.
3. Save the pages and deploy:
   `pnpm --dir frontend build && cd cloudflare/front && node collect.mjs && npx wrangler deploy`
4. `deploy/azure/setup.sh` prints four names for `wrangler.jsonc` and sets
   `AZURE_CLIENT_SECRET`. Deploy again.
5. `node cloudflare/make-secret.mjs front azureuser@<server>`, and in `backend/.env`:
   `SPARROW_FRONT_URL=https://<the domain>`, `SPARROW_SLEEP=azure`.
6. `npx wrangler secret put ALERT_WEBHOOK`: paste the Discord webhook address from the server's
   `backend/.env`. Azure's spending is then told in the same channel each morning.

After changing `/welcome`, `/start` or `/waking`, repeat step 3.

## Changing a password

Run `make-secret.mjs` again. Nothing stops working meanwhile. It refuses while a site is being
built, because the vault's password needs the office restarted.

## Tests

`node --test "test/*.test.js"` in each folder: every way in we could think of, tried.
`node test/engine.mjs` in `front/` runs it for a browser, with a pretend Azure and server.

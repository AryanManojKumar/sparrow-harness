/**
 * The stamp on every request. The secret itself never travels: the office signs
 * what it is asking for, and this checks the signature with its own copy.
 *
 * Signed: version, method, path, time, a one-time number, and the SHA-256 of the
 * body. The office's half is backend/src/sparrow/vault.py; test/vectors.json
 * holds a stamp both sides must agree on.
 */
export const WINDOW_SECONDS = 120;
const NONCE = /^[0-9a-f]{32}$/;
const HASH = /^[0-9a-f]{64}$/;
const SECRET_MIN = 64;

const text = new TextEncoder();

export function canonical({ method, path, time, nonce, bodyHash }) {
  return ["v1", method, path, time, nonce, bodyHash].join("\n");
}

function unhex(hex) {
  return Uint8Array.from(hex.match(/../g), (b) => parseInt(b, 16));
}

export function hex(buffer) {
  return [...new Uint8Array(buffer)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export async function sha256(bytes) {
  return hex(await crypto.subtle.digest("SHA-256", bytes));
}

/** Usable secrets, current first. A short or missing one is not a secret. */
export function secrets(env) {
  return [env.STAMP_SECRET, env.STAMP_SECRET_OLD].filter(
    (s) => typeof s === "string" && s.length >= SECRET_MIN
  );
}

/**
 * The stamp's parts if it is genuine and fresh, else null. Reads headers only,
 * so a stranger cannot make the vault read a body. `crypto.subtle.verify`
 * compares in constant time.
 */
export async function check(request, env, nowSeconds) {
  const h = request.headers;
  const time = h.get("x-sparrow-time") ?? "";
  const nonce = h.get("x-sparrow-nonce") ?? "";
  const bodyHash = h.get("x-sparrow-body") ?? "";
  const stamp = h.get("x-sparrow-stamp") ?? "";
  if (!/^\d{10}$/.test(time) || !NONCE.test(nonce)) return null;
  if (!HASH.test(bodyHash) || !HASH.test(stamp)) return null;
  if (Math.abs(nowSeconds - Number(time)) > WINDOW_SECONDS) return null;

  const url = new URL(request.url);
  const path = url.pathname + url.search;
  const signed = text.encode(canonical({ method: request.method, path, time, nonce, bodyHash }));
  for (const secret of secrets(env)) {
    const key = await crypto.subtle.importKey(
      "raw", text.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["verify"]
    );
    if (await crypto.subtle.verify("HMAC", key, unhex(stamp), signed)) {
      return { nonce, bodyHash, time: Number(time) };
    }
  }
  return null;
}

/** The body, or null if it is too big or is not the one that was stamped. */
export async function readBody(request, bodyHash, limit) {
  const all = await readUpTo(request, limit);
  return all && (await sha256(all)) === bodyHash ? all : null;
}

/** The body, or null if it is too big. */
export async function readUpTo(request, limit) {
  const chunks = [];
  let size = 0;
  if (request.body) {
    const reader = request.body.getReader();
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > limit) {
        await reader.cancel();
        return null;
      }
      chunks.push(value);
    }
  }
  const all = new Uint8Array(size);
  let at = 0;
  for (const c of chunks) {
    all.set(c, at);
    at += c.byteLength;
  }
  return all;
}

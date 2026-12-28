/**
 * What may be asked for. The body is rebuilt field by field from this list, so
 * anything not named here never reaches ElevenLabs.
 */
export const MAX_REFERENCES = 10;
const PROMPT_MAX = 20_000;

const oneOf = (...allowed) => (v) => allowed.includes(v);
const words = (max) => (v) => typeof v === "string" && v.length > 0 && v.length <= max;

const IMAGE = {
  prompt: words(PROMPT_MAX),
  aspect_ratio: oneOf("3:2", "1:1", "2:3"),
  quality: oneOf("low", "medium", "high"),
  resolution: oneOf("1K", "2K"),
};
const VIDEO = {
  prompt: words(PROMPT_MAX),
  aspect_ratio: oneOf("16:9", "9:16"),
  resolution: oneOf("720p", "1080p"),
  generate_audio: (v) => typeof v === "boolean",
  negative_prompt: words(PROMPT_MAX),
  seed: (v) => Number.isInteger(v) && v >= 0 && v <= 0xffffffff,
};

export const list = (value) =>
  String(value ?? "").split(",").map((s) => s.trim()).filter(Boolean);

export class Refused extends Error {}

/**
 * Base64 and nothing else. The built-in decoder says so in a sixth of the time a
 * pattern takes, and a picture is most of the 10 ms of work that Cloudflare's
 * free plan allows a request.
 */
function isBase64(v) {
  if (typeof v !== "string") return false;
  try {
    return atob(v).length > 0;
  } catch {
    return false;
  }
}

/** Only pictures sent inline. An address would make ElevenLabs fetch it for us. */
function references(images) {
  if (!Array.isArray(images) || images.length > MAX_REFERENCES) {
    throw new Refused("images: too many, or not a list");
  }
  return images.map((i) => {
    if (i?.type !== "inline_base64" || !/^image\/(png|jpeg|webp)$/.test(i.mime_type ?? "") ||
        !isBase64(i.content_base64)) {
      throw new Refused("images: only inline pictures");
    }
    return { type: i.type, content_base64: i.content_base64, mime_type: i.mime_type };
  });
}

export function media(kind, body, env) {
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new Refused("not an object");
  const rules = kind === "image" ? IMAGE : VIDEO;
  const models = list(kind === "image" ? env.IMAGE_MODELS : env.VIDEO_MODELS);
  if (!models.includes(body.model_id)) throw new Refused("model_id: not allowed");
  if (!("prompt" in body)) throw new Refused("prompt: missing");
  const out = { model_id: body.model_id };
  for (const [name, value] of Object.entries(body)) {
    if (name === "model_id") continue;
    if (name === "images" && kind === "image") {
      out.images = references(value);
      continue;
    }
    // hasOwn: "constructor" is not a rule.
    if (!Object.hasOwn(rules, name) || !rules[name](value)) throw new Refused(`${name.slice(0, 40)}: not allowed`);
    out[name] = value;
  }
  return out;
}

export function textCall(body, env) {
  if (!body || typeof body !== "object" || !Array.isArray(body.messages)) {
    throw new Refused("messages: missing");
  }
  if (!list(env.TEXT_MODELS).includes(body.model)) throw new Refused("model: not allowed");
  return body;
}

/** Only what the office reads, so nothing about the account comes back with it. */
export function answer(json) {
  const out = {};
  for (const name of ["id", "status", "content_url"]) {
    if (typeof json?.[name] === "string") out[name] = json[name];
  }
  const why = json?.error ?? json?.error_message ?? json?.detail;
  if (why) out.error = (typeof why === "string" ? why : JSON.stringify(why)).slice(0, 300);
  return out;
}

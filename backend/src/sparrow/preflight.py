"""Does this machine have everything Sparrow needs? Lock files cover the code
libraries; this covers what they cannot — programs, a browser, settings.

    uv run --frozen python -m sparrow.preflight office
    uv run --frozen --extra workshop python -m sparrow.preflight workshop

Run by `deploy/setup-*.sh` before it starts any service, and by the office at
startup (`report_at_startup`), which sends what is missing to the alert channel.

It exists because of ffmpeg: absent, a build does not fail — the video ships as
generated, 46 MB with a visible seam (measured, umbra-flats) — and the only
trace was a line in a run log. So a finding is one of two kinds:

- **required**: Sparrow does not work without it. The setup script will not
  start the services.
- **degraded**: it runs, but something is worse or unprotected.

Findings name settings, never their values.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[3]
NODE_MAJOR = 22


@dataclass(frozen=True)
class Missing:
    what: str
    fix: str
    required: bool = True

    def line(self) -> str:
        return f"{'MISSING ' if self.required else 'DEGRADED'}  {self.what} — {self.fix}"


def setting(env: Mapping[str, str | None], name: str) -> str:
    """A setting's value, or "" if it was never filled in. `KEY=   # a hint`
    parses as the value "# a hint", so an untouched template line would
    otherwise look configured."""
    value = (env.get(name) or "").strip()
    untouched = value.startswith("#") or value.endswith("...") or "<your" in value
    return "" if untouched else value


# ------------------------------------------------------------ programs

def _node_major() -> int | None:
    node = shutil.which("node")
    if not node:
        return None
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r"v(\d+)", out.strip())
    return int(m.group(1)) if m else None


def _has_chromium() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        from sparrow.browser import launch
        with sync_playwright() as pw:
            # Opened, not just found: on a fresh server the file can be there
            # while the system libraries it needs are not.
            launch(pw).close()
            return True
    except Exception:  # noqa: BLE001 — any failure to answer means it is unusable
        return False


def _jail_works() -> bool:
    try:
        return subprocess.run(["bwrap", "--ro-bind", "/", "/", "--unshare-user", "true"],
                              capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _browser() -> list[Missing]:
    return [] if _has_chromium() else [
        Missing("Chromium", "uv run playwright install chromium")]


def _node() -> list[Missing]:
    major = _node_major()
    return [] if major and major >= NODE_MAJOR else [
        Missing(f"Node {NODE_MAJOR}+", f"found {f'v{major}' if major else 'none'}")]


def _jail() -> list[Missing]:
    return [] if _jail_works() else [
        Missing("a working bwrap jail", "install bubblewrap, and set "
                "kernel.apparmor_restrict_unprivileged_userns=0 (Ubuntu 24.04)")]


def _ffmpeg() -> list[Missing]:
    gone = [t for t in ("ffmpeg", "ffprobe") if not shutil.which(t)]
    return [Missing(" and ".join(gone), "generated videos ship uncompressed (tens of MB) and "
                    "with a visible loop seam; install ffmpeg", required=False)] if gone else []


# --------------------------------------------------------------- roles

_PROVIDER_KEYS = {"azure": ("AZURE_APIM_KEY", "AZURE_APIM_BASE_URL"),
                  "openai": ("OPENAI_API_KEY",), "anthropic": ("ANTHROPIC_API_KEY",)}


def office_process(env: Mapping[str, str | None]) -> list[Missing]:
    """What the office and gateway need: tools, browser, `backend/.env`."""
    rooms = setting(env, "SPARROW_ROOMS").lower()
    # With rooms every page is opened in a container, never on this machine.
    out = [*([] if rooms else _browser()), *_ffmpeg()]
    provider = (setting(env, "SPARROW_PROVIDER") or "openai").lower()
    if rooms not in ("", "docker", "azure"):
        out.append(Missing("SPARROW_ROOMS", "must be docker, azure or empty"))
    needs = {"": ["WORKSHOP_TOKEN"], "docker": ["SPARROW_ROOM_LLM_URL"],
             "azure": ["SPARROW_ROOM_LLM_URL", "SPARROW_ROOM_ENVIRONMENT", "SPARROW_ROOM_REGION",
                       "SPARROW_ROOM_IMAGE", "SPARROW_OFFICE_PUBLIC_IP"]}
    keys = [*_PROVIDER_KEYS.get(provider, ()), "GATEWAY_SECRET", *needs.get(rooms, [])]
    if provider not in _PROVIDER_KEYS:
        out.append(Missing("SPARROW_PROVIDER", "must be azure, openai or anthropic"))
    if setting(env, "SPARROW_AUTH").lower() != "off":
        keys += ["AUTH0_DOMAIN", "AUTH0_AUDIENCE"]
    out += [Missing(k, "set it in backend/.env") for k in keys if not setting(env, k)]
    if database := setting(env, "DATABASE_URL"):
        at = urlsplit(database)
        safe = {"sslmode=require", "sslmode=verify-ca", "sslmode=verify-full"}
        if at.scheme not in ("postgres", "postgresql"):
            out.append(Missing("DATABASE_URL", "must start with postgresql://"))
        elif at.hostname not in ("localhost", "127.0.0.1", "::1") and not safe & set(at.query.split("&")):
            out.append(Missing("DATABASE_URL", "must end with ?sslmode=require: without it the "
                               "password and everything else can cross the network unencrypted"))
    own_key = setting(env, "ELEVENLABS_API_KEY") or setting(env, "elevenlabs")
    if setting(env, "SPARROW_VAULT_URL"):
        if not setting(env, "SPARROW_VAULT_URL").startswith("https://"):
            out.append(Missing("SPARROW_VAULT_URL", "must start with https://"))
        if len(setting(env, "SPARROW_VAULT_SECRET")) < 64:
            out.append(Missing("SPARROW_VAULT_SECRET", "make it with cloudflare/make-secret.mjs"))
        if own_key:
            out.append(Missing("isolation", "the ElevenLabs key is on this machine although the "
                               "vault holds it; delete the line from backend/.env"))
    elif not own_key:
        out.append(Missing("ELEVENLABS_API_KEY", "no images or video can be generated",
                           required=False))
    return out


def office(env: Mapping[str, str | None], console: Mapping[str, str | None]) -> list[Missing]:
    """The whole office SERVER: also the console, and what being public demands."""
    out = [*office_process(env), *_node(), *([] if setting(env, "SPARROW_ROOMS") else _jail())]
    out += [Missing(k, "set it in frontend/.env.local")
            for k in ("AUTH0_DOMAIN", "AUTH0_CLIENT_ID", "AUTH0_CLIENT_SECRET", "AUTH0_SECRET",
                      "AUTH0_AUDIENCE", "APP_BASE_URL") if not setting(console, k)]
    if "off" in (setting(env, "SPARROW_AUTH").lower(), setting(console, "SPARROW_AUTH").lower()):
        out.append(Missing("sign-in", "SPARROW_AUTH=off gives every visitor every project; "
                           "remove it from backend/.env and frontend/.env.local"))
    preview = (urlsplit(setting(env, "SPARROW_PREVIEW_URL")).hostname or "").lower()
    app = (urlsplit(setting(console, "APP_BASE_URL")).hostname or "").lower()
    # One person, over an SSH tunnel: the website answers on loopback only.
    private = setting(env, "SPARROW_PRIVATE_TEST").lower() == "on"
    here = app == "localhost" and (not preview or preview == "localhost")
    if private and not here:
        out.append(Missing("SPARROW_PRIVATE_TEST", "is for localhost only; remove the line from "
                           "backend/.env before using a public address"))
    if "localhost" in setting(console, "APP_BASE_URL") and not private:
        out.append(Missing("APP_BASE_URL", "still localhost; set the public https address"))
    if (setting(env, "SPARROW_BUILDER") or "agent").lower() != "agent":
        out.append(Missing("SPARROW_BUILDER", "only `agent` may build on a server; remove "
                           "the line from backend/.env"))
    if private and here:
        pass
    elif not preview or preview.endswith("localhost"):
        out.append(Missing("SPARROW_PREVIEW_URL", "set the https address built sites are shown "
                           "under in backend/.env, on a domain of its own"))
    elif preview.split(".")[-2:] == app.split(".")[-2:]:
        out.append(Missing("SPARROW_PREVIEW_URL", "shares a domain with APP_BASE_URL, so a built "
                           "site can set cookies for the console; use a separate domain",
                           required=False))
    if not setting(env, "SPARROW_ALERT_WEBHOOK"):
        out.append(Missing("SPARROW_ALERT_WEBHOOK", "nobody is told when something breaks",
                           required=False))
    try:
        monthly = float(setting(env, "SPARROW_MONTHLY_SPEND_USD") or 0) > 0
    except ValueError:
        monthly = False
    if not monthly:
        out.append(Missing("SPARROW_MONTHLY_SPEND_USD", "not set: only the AI provider's own limit "
                           "caps a whole month", required=False))
    for name, what in (("SPARROW_DAILY_SPEND_USD", "spending cap per user"),
                       ("SPARROW_TOTAL_DAILY_SPEND_USD", "spending cap across all users"),
                       ("SPARROW_DAILY_IMAGES", "image limit per user"),
                       ("SPARROW_DAILY_VIDEOS", "video limit per user"),
                       ("SPARROW_TOTAL_DAILY_IMAGES", "image limit across all users"),
                       ("SPARROW_TOTAL_DAILY_VIDEOS", "video limit across all users")):
        try:
            off = bool(setting(env, name)) and float(setting(env, name)) <= 0
        except ValueError:
            off = False         # the code falls back to its default
        if off:
            out.append(Missing(name, f"0 means no {what}", required=False))
    return out


def workshop(env: Mapping[str, str | None], root: Path = ROOT) -> list[Missing]:
    """The workshop server. Holding a provider key here is itself a failure:
    it runs code a model wrote."""
    out = [*_browser(), *_node(), *_ffmpeg()]
    if not shutil.which("git"):
        out.append(Missing("git", "checkpoints and undo use it"))
    out += _jail()
    deps = Path(setting(env, "WORKSHOP_DEPS") or root / "scaffold")
    if not (deps / "node_modules").is_dir():
        out.append(Missing("site libraries", f"run pnpm install in {deps}"))
    if len(setting(env, "WORKSHOP_TOKEN")) < 24:
        out.append(Missing("WORKSHOP_TOKEN", "set it in backend/workshop.env, the same value "
                           "as the office's"))
    neighbour = setting(env, "WORKSHOP_NEIGHBOUR")
    if neighbour and os.access(neighbour, os.R_OK | os.X_OK):
        out.append(Missing("isolation", f"this user can look inside {neighbour}, the office's "
                           "folder; it must belong to another user, with mode 750"))
    if (root / "backend" / ".env").exists():
        out.append(Missing("isolation", "backend/.env is on this machine; the office's keys "
                           "must never be here — delete it"))
    return out


# ------------------------------------------------------------- startup

def _report(env: Mapping[str, str | None], state: Path) -> None:
    from sparrow import alerts

    found = office_process(env)
    names = sorted(m.what for m in found)
    try:
        before = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        before = []
    # Remembered on disk, so a restart (or `--reload`, on every save) says
    # nothing new; only a change is worth a message.
    if names == before:
        return
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps(names), encoding="utf-8")
    if found:
        alerts.notify("preflight", "This machine is missing something Sparrow needs",
                      "\n".join(m.line() for m in found))


def report_at_startup() -> threading.Thread:
    """Check in the background: starting a browser driver takes a second, and
    the office must not wait for it — or fail because of it."""
    def run() -> None:
        try:
            _report(os.environ, ROOT / "logs" / "preflight.json")
        except Exception:  # noqa: BLE001 — a check must never stop the server
            pass

    t = threading.Thread(target=run, daemon=True, name="preflight")
    t.start()
    return t


def main(argv: list[str] | None = None) -> int:
    role = (argv if argv is not None else sys.argv[1:])[:1]
    if role == ["office"]:
        found = office({**dotenv_values(ROOT / "backend" / ".env"), **os.environ},
                       dotenv_values(ROOT / "frontend" / ".env.local"))
    elif role == ["workshop"]:
        found = workshop({**dotenv_values(ROOT / "backend" / "workshop.env"), **os.environ})
    else:
        print("usage: python -m sparrow.preflight office|workshop", file=sys.stderr)
        return 2
    for m in found:
        print(m.line())
    if not found:
        print("everything is in place")
    return 1 if any(m.required for m in found) else 0


if __name__ == "__main__":
    sys.exit(main())

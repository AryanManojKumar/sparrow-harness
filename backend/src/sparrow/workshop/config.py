"""Workshop settings, read from the environment once.

Deliberately NOT read from `backend/.env`: that file holds the office's provider
keys, and a workshop process that loads it has defeated the point of being a
separate process. The workshop's own settings live in `backend/workshop.env`
(or the real environment), and none of them is a provider credential.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[4]


def _node_dir() -> Path | None:
    node = shutil.which("node")
    return Path(node).resolve().parent.parent if node else None


@dataclass(frozen=True)
class WorkshopConfig:
    # Where projects live: <root>/<pid>/{workspace,dsh-home,checkpoints.git}.
    root: Path
    # Shared secret the office presents on every call. Required: an
    # unauthenticated workshop is a remote code execution endpoint.
    token: str
    # A scaffold checkout WITH node_modules. Mounted read-only into every jail
    # as the project's node_modules — the stack is fixed (CLAUDE.md §9), so one
    # install serves every project and nothing is installed at runtime.
    deps: Path
    # A Node install prefix (contains bin/node). Mounted read-only.
    node: Path
    # The office's LLM gateway, as the agent inside the jail will reach it.
    # The workshop never names a real model: it asks for "studio" and the
    # gateway decides what that means (`sparrow.gateway`).
    llm_url: str
    # Seconds an idle agent runtime is kept warm before it is closed.
    idle_seconds: int = 900
    # The gateway's MCP endpoint, where the agent's generate_asset tool lives.
    # Empty means "derive from llm_url" (same host, /mcp).
    mcp_url: str = ""
    # Production: refuse to start unless every address in `forbidden` is
    # unreachable from INSIDE a jail (`isolation.py`). Off by default, so a
    # laptop with no firewall still runs; the server's unit file turns it on.
    require_isolation: bool = False
    # The one project this workshop serves, when it is a container (`room.py`).
    room: str = ""
    # host:port pairs the agent must never reach. The instance metadata
    # service is always included: on any cloud it describes the machine and,
    # given an identity, hands out credentials for the cloud account.
    forbidden: tuple[tuple[str, int], ...] = (("169.254.169.254", 80), ("168.63.129.16", 80))

    @property
    def assets_url(self) -> str:
        if self.mcp_url:
            return self.mcp_url
        return self.llm_url.split("/llm/")[0].rstrip("/") + "/mcp"

    @classmethod
    def load(cls) -> "WorkshopConfig":
        env = {**dotenv_values(ROOT / "backend" / "workshop.env"), **os.environ}
        token = (env.get("WORKSHOP_TOKEN") or "").strip()
        if len(token) < 24:
            raise RuntimeError(
                "WORKSHOP_TOKEN must be set (24+ characters) — the workshop runs "
                "model-written code and must not accept unauthenticated calls")
        node = Path(env["WORKSHOP_NODE"]) if env.get("WORKSHOP_NODE") else _node_dir()
        if node is None or not (node / "bin" / "node").exists():
            raise RuntimeError("WORKSHOP_NODE must point at a Node prefix containing bin/node")
        deps = Path(env.get("WORKSHOP_DEPS") or ROOT / "scaffold")
        if not (deps / "node_modules").is_dir():
            raise RuntimeError(f"WORKSHOP_DEPS={deps} has no node_modules — run pnpm install there")
        return cls(
            root=Path(env.get("WORKSHOP_ROOT") or ROOT / "workshop-data").resolve(),
            token=token,
            deps=deps.resolve(),
            node=node.resolve(),
            llm_url=env.get("WORKSHOP_LLM_URL") or "http://127.0.0.1:8001/llm/v1",
            idle_seconds=int(env.get("WORKSHOP_IDLE_SECONDS") or 900),
            mcp_url=env.get("WORKSHOP_MCP_URL") or "",
            require_isolation=(env.get("WORKSHOP_REQUIRE_ISOLATION") or "").strip().lower()
            in {"1", "true", "on", "yes"},
            forbidden=parse_forbidden(env.get("WORKSHOP_FORBIDDEN") or ""),
            room=(os.environ.get("WORKSHOP_ROOM") or "").strip(),
        )


METADATA = ("169.254.169.254", 80)
# Azure's: the settings of the machine, on an address that looks public.
PLATFORM = ("168.63.129.16", 80)


def parse_forbidden(spec: str) -> tuple[tuple[str, int], ...]:
    """`WORKSHOP_FORBIDDEN=10.0.0.2:22,10.0.0.2:8000` — the office's other ports,
    say — on top of the metadata service, which is always forbidden."""
    out = [METADATA, PLATFORM]
    for item in (s.strip() for s in spec.split(",")):
        if not item:
            continue
        host, sep, port = item.rpartition(":")
        if not sep or not host or not port.isdigit():
            raise RuntimeError(f"WORKSHOP_FORBIDDEN: {item!r} is not host:port")
        if (host, int(port)) not in out:
            out.append((host, int(port)))
    return tuple(out)

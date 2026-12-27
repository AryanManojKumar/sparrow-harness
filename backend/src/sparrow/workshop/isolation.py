"""Can the agent reach what it must never reach? Asked from inside a real jail.

The jail shares the network on purpose — the agent browses, fetches, and its
plugins call out. So what stops it reaching the cloud's instance metadata
service (which describes the machine and, given an identity, hands out
credentials for the cloud account) or the office's private ports is not the
jail but the host's firewall (`deploy/workshop-firewall.sh`).

A firewall that was never applied, or was lost on a rebuild, fails silently:
everything keeps working and the agent can read the metadata. So in production
(`WORKSHOP_REQUIRE_ISOLATION=1`) the workshop checks before it accepts a single
request, and refuses to start if any forbidden address answers.

The probe runs in a jail built by the same `jail_argv` the agent gets, as the
same user, so it sees exactly the network the agent sees. A probe from the
workshop process itself would not: the firewall keys on the user, and the
check must hold for what runs inside.
"""
from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from sparrow.workshop.config import WorkshopConfig
from sparrow.workshop.jail import JailMounts, jail_argv

# Exit 0 only if a TCP connection is established. Unreachable and timed out mean
# "blocked", and so does refused — except on this machine's own addresses, where
# it means the firewall let the question through and nobody was listening YET:
# the office may simply start after the workshop.
_PROBE = """
const [host, port] = process.argv.slice(1);
const own = Object.values(require('os').networkInterfaces()).flat().map(i => i.address);
const s = require('net').connect({host, port: Number(port), timeout: 2500});
s.on('connect', () => { s.destroy(); process.exit(0); });
s.on('timeout', () => { s.destroy(); process.exit(2); });
s.on('error', e => process.exit(e.code === 'ECONNREFUSED' && own.includes(host) ? 0 : 3));
"""


@dataclass(frozen=True)
class Finding:
    host: str
    port: int
    reachable: bool

    def line(self) -> str:
        return f"{self.host}:{self.port} {'REACHABLE' if self.reachable else 'blocked'}"


def probe(cfg: WorkshopConfig, host: str, port: int, run=subprocess.run) -> bool:
    """True if `host:port` accepts a connection from inside a jail."""
    with tempfile.TemporaryDirectory(dir=cfg.root, prefix=".isolation-") as tmp:
        ws, home = Path(tmp) / "workspace", Path(tmp) / "home"
        ws.mkdir()
        home.mkdir()
        (ws / "node_modules").mkdir()            # the mount point every jail has
        m = JailMounts(workspace=ws, home=home, node=cfg.node,
                       node_modules=cfg.deps / "node_modules")
        argv = jail_argv(m, [str(cfg.node / "bin" / "node"), "-e", _PROBE, host, str(port)], {})
        try:
            r = run(argv, capture_output=True, timeout=15)
        except subprocess.TimeoutExpired:
            return False
        return r.returncode == 0


def check(cfg: WorkshopConfig, run=subprocess.run) -> list[Finding]:
    return [Finding(h, p, probe(cfg, h, p, run)) for h, p in cfg.forbidden]


def enforce(cfg: WorkshopConfig, run=subprocess.run) -> list[Finding]:
    """Raise if isolation is required and anything forbidden is reachable."""
    findings = check(cfg, run)
    open_ = [f for f in findings if f.reachable]
    if cfg.require_isolation and open_:
        raise RuntimeError(
            "refusing to start: the agent's jail can reach "
            + ", ".join(f"{f.host}:{f.port}" for f in open_)
            + ". Apply deploy/workshop-firewall.sh (and run the workshop as the "
              "user it restricts), or unset WORKSHOP_REQUIRE_ISOLATION on a "
              "machine that is not a server.")
    return findings

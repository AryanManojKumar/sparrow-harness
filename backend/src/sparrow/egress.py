"""The one door to the internet for a browser that opens other people's pages.

A page Sparrow studies, or one of its scripts, or a redirect, can name an address
on this machine or the private network: the cloud's metadata service, the office's
own API. So those browsers get a proxy instead of a network. For each connection
it looks the name up, refuses unless every address is on the public internet, and
connects to the address it checked, so a name that changes its answer between the
check and the connection gains nothing.

It speaks just enough HTTP for Chromium: CONNECT for https and websockets, and
plain requests one at a time. It never looks inside a tunnel.
"""
from __future__ import annotations

import contextlib
import ipaddress
import re
import select
import socket
import socketserver
import threading
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

PORTS = {80, 443}
# Public by its number and Azure's own by its use: DNS, and the agent's settings.
CLOUD = {ipaddress.ip_address("168.63.129.16")}
# Addresses that carry an IPv4 one inside, which would be reached instead.
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
_HEAD_MAX = 65_536
_IDLE = 60.0


class Refused(Exception):
    pass


def public(address: str) -> bool:
    """Whether this is an ordinary address on the public internet."""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if any(ip in net for net in _NAT64) or ip.sixtofour or ip.teredo:
            return False
        ip = ip.ipv4_mapped or ip
    return ip.is_global and not ip.is_multicast and not ip.is_reserved and ip not in CLOUD


def dial(host: str, port: int, timeout: float = 15.0) -> socket.socket:
    """A connection to `host`, or Refused. One private answer refuses them all."""
    if port not in PORTS:
        raise Refused(f"port {port}")
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise OSError(f"no address for {host[:80]}") from e
    if not found or not all(public(info[4][0]) for info in found):
        raise Refused(f"{host[:80]} is not on the public internet")
    last: OSError | None = None
    for family, kind, proto, _, where in found:
        s = socket.socket(family, kind, proto)
        s.settimeout(timeout)
        try:
            s.connect(where)
            return s
        except OSError as e:
            s.close()
            last = e
    raise last or OSError("no route")


def _pipe(a: socket.socket, b: socket.socket) -> None:
    """Copy both ways until either side is done."""
    while True:
        ready, _, broken = select.select([a, b], [], [a, b], _IDLE)
        if broken or not ready:
            return
        for s in ready:
            data = s.recv(65_536)
            if not data:
                return
            (b if s is a else a).sendall(data)


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        out = None
        try:
            self.request.settimeout(_IDLE)
            head = b""
            while b"\r\n\r\n" not in head:
                more = self.request.recv(8192)
                if not more or len(head) > _HEAD_MAX:
                    return
                head += more
            head, rest = head.split(b"\r\n\r\n", 1)
            first, *lines = head.decode("latin-1").split("\r\n")
            method, target, _ = first.split(" ", 2)
            if method == "CONNECT":
                host, _, port = target.rpartition(":")
                out = dial(host.strip("[]"), int(port))
                self.request.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                out.sendall(rest) if rest else None
            else:
                u = urlsplit(target)
                if u.scheme != "http" or not u.hostname:
                    raise Refused("not a web address")
                out = dial(u.hostname, u.port or 80)
                path = (u.path or "/") + (f"?{u.query}" if u.query else "")
                # One request each: a second on the same connection could name a
                # different host, and only this one was checked.
                keep = [ln for ln in lines
                        if not re.match(r"(proxy-|connection:|keep-alive:|upgrade:|host:)", ln, re.I)]
                out.sendall("\r\n".join([f"{method} {path} HTTP/1.1", f"Host: {u.netloc.rpartition('@')[2]}",
                                         *keep, "Connection: close", "", ""]).encode("latin-1") + rest)
            _pipe(self.request, out)
        except Refused:
            self._say(b"403 Forbidden")
        except (OSError, ValueError):
            self._say(b"502 Bad Gateway")
        finally:
            if out is not None:
                out.close()

    def _say(self, status: bytes) -> None:
        with contextlib.suppress(OSError):
            self.request.sendall(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")


class _Tcp(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 128


@contextlib.contextmanager
def proxy(unix: Path | None = None) -> Iterator[str]:
    """Run the door. Yields its address: a loopback port, or a socket file that
    can be put inside a jail which has no network at all."""
    if unix is None:
        server = _Tcp(("127.0.0.1", 0), _Handler)
        where = f"http://127.0.0.1:{server.server_address[1]}"
    else:
        class _Unix(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True
            request_queue_size = 128
        server = _Unix(str(unix), _Handler)
        where = str(unix)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                     name="egress", daemon=True).start()
    try:
        yield where
    finally:
        server.shutdown()
        server.server_close()

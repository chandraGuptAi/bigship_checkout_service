"""Store-URL normalisation and SSRF protection for every outbound call to merchant-controlled hosts.

``check_outbound_url`` resolves the host and rejects private, loopback, link-local, multicast, reserved and
CGNAT ranges. To close the DNS-rebinding gap, the outbound HTTP transport (Phase 2) must connect to one of the
returned ``addresses`` instead of resolving the host again.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

Resolver = Callable[[str, int], Awaitable[list[str]]]

_ALLOWED_PORTS = frozenset({443, 8443})
_ALLOWED_PORTS_LOCAL = _ALLOWED_PORTS | {80, 8080}
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


class UnsafeUrlError(ValueError):
    """The URL is not allowed as an outbound or store destination. ``reason`` is a stable machine code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class SiteUrl:
    origin: str  # scheme://host[:port], lower-case, no trailing slash
    host: str  # IDNA-encoded lower-case host
    port: int
    scheme: str
    path: str = ""  # normalised, no trailing slash ("" for the root)

    @property
    def canonical(self) -> str:
        """Origin plus path: the identity of a WordPress site (WordPress may live in a subdirectory)."""
        return self.origin + self.path


@dataclass(frozen=True, slots=True)
class SafeTarget:
    site: SiteUrl
    addresses: tuple[str, ...]


def normalise_site_url(url: str, *, allow_http: bool = False) -> SiteUrl:
    """Validate and canonicalise a store URL. Paths are allowed (WordPress in a subdirectory); query and fragment are not."""
    if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() or ord(c) < 32 for c in url):
        raise UnsafeUrlError("malformed_url")
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme != "https" and not (allow_http and scheme == "http"):
        raise UnsafeUrlError("scheme_not_allowed")
    if parts.username is not None or parts.password is not None:
        raise UnsafeUrlError("credentials_in_url")
    if parts.query or parts.fragment:
        raise UnsafeUrlError("query_or_fragment_not_allowed")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise UnsafeUrlError("missing_host")
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise UnsafeUrlError("invalid_host") from exc
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise UnsafeUrlError("invalid_port") from exc
    # Production: standard TLS ports only. Local development (allow_http): also unprivileged ports, so a local
    # WordPress on e.g. http://localhost:18180 can be connected.
    if not (port in _ALLOWED_PORTS or (allow_http and (port in _ALLOWED_PORTS_LOCAL or 1024 <= port <= 65535))):
        raise UnsafeUrlError("port_not_allowed")
    default = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    origin = f"{scheme}://{host}" + ("" if default else f":{port}")
    path = parts.path.rstrip("/")
    if path and (not path.startswith("/") or "//" in path or any(seg in (".", "..") for seg in path.split("/"))):
        raise UnsafeUrlError("invalid_path")
    if len(path) > 512 or not re.fullmatch(r"[A-Za-z0-9/._~%-]*", path):
        raise UnsafeUrlError("invalid_path")
    return SiteUrl(origin=origin, host=host, port=port, scheme=scheme, path=path)


def is_public_ip(addr: str) -> bool:
    ip = ipaddress.ip_address(addr)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT:
        return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local)


async def _system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


async def check_outbound_url(
    url: str,
    *,
    allow_private: bool = False,
    resolver: Resolver | None = None,
    timeout_s: float = 2.0,
) -> SafeTarget:
    site = normalise_site_url(url, allow_http=allow_private)
    try:
        literal = ipaddress.ip_address(site.host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        if not allow_private and not is_public_ip(str(literal)):
            raise UnsafeUrlError("private_address")
        return SafeTarget(site, (str(literal),))
    if site.host == "localhost" or site.host.endswith((".localhost", ".internal", ".local")):
        if not allow_private:
            raise UnsafeUrlError("private_address")
    try:
        addrs = await asyncio.wait_for((resolver or _system_resolver)(site.host, site.port), timeout_s)
    except (TimeoutError, OSError) as exc:
        raise UnsafeUrlError("dns_resolution_failed") from exc
    if not addrs:
        raise UnsafeUrlError("dns_resolution_failed")
    if not allow_private and not all(is_public_ip(a) for a in addrs):
        raise UnsafeUrlError("private_address")
    return SafeTarget(site, tuple(addrs))

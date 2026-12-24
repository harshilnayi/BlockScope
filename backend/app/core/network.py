"""
Client address resolution.

The rate limiter, the API-key IP allow-list and the request log all need the
address of the client that sent a request.  Behind a reverse proxy the TCP
peer is the proxy, and the client address is carried in ``X-Forwarded-For``.
That header is set by whoever sends the request, so it is only read when the
TCP peer is one of the proxies listed in ``TRUSTED_PROXIES``.

uvicorn has its own handling of the header: by default it rewrites the
client address from ``X-Forwarded-For`` for every connection that comes from
127.0.0.1, before this code runs.  Start uvicorn with ``--no-proxy-headers``
(the Dockerfiles and docker-compose.yml do) so that this module is the only
place where the header is interpreted.
"""

import ipaddress
from functools import lru_cache
from typing import Optional, Sequence, Tuple, Union

from app.core.config import settings
from starlette.requests import HTTPConnection

_Address = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
_Network = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]

UNKNOWN_CLIENT = "unknown"


@lru_cache(maxsize=8)
def _parse_networks(entries: Tuple[str, ...]) -> Tuple[_Network, ...]:
    """Parse configured proxy entries once per distinct configuration."""
    return tuple(ipaddress.ip_network(entry, strict=False) for entry in entries)


def _parse_address(value: str) -> Optional[_Address]:
    """Return ``value`` as an IP address, or ``None`` if it is not one."""
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _is_trusted(address: Optional[_Address], networks: Sequence[_Network]) -> bool:
    if address is None:
        return False
    return any(address.version == network.version and address in network for network in networks)


def get_client_ip(
    request: HTTPConnection, trusted_proxies: Optional[Sequence[str]] = None
) -> str:
    """
    Return the address of the client that sent ``request``.

    The TCP peer address is returned unless the peer is a trusted proxy.  In
    that case ``X-Forwarded-For`` is read from right to left, skipping
    entries that are themselves trusted proxies; the first entry that is not
    a trusted proxy is the client.  Entries to the left of it were supplied
    by the client and are ignored.  A malformed entry ends the walk, so a
    forged value can never be returned.

    Args:
        request: Incoming request or connection.
        trusted_proxies: Proxy addresses or CIDR ranges.  Defaults to
            ``settings.TRUSTED_PROXIES``.

    Returns:
        Client address as a string, or ``"unknown"`` when the server did not
        report a peer address.
    """
    peer = request.client.host if request.client else None
    if not peer:
        return UNKNOWN_CLIENT

    entries = settings.TRUSTED_PROXIES if trusted_proxies is None else trusted_proxies
    if not entries:
        return peer

    networks = _parse_networks(tuple(entries))
    if not _is_trusted(_parse_address(peer), networks):
        return peer

    forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
    client = peer
    for hop in reversed([part for part in forwarded.split(",") if part.strip()]):
        address = _parse_address(hop)
        if address is None:
            break
        client = str(address)
        if not _is_trusted(address, networks):
            break
    return client

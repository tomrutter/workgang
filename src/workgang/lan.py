"""Addresses for reaching Workgang from another device on the local network (G4, T103 section 3).

Standard library only (no psutil or netifaces), and Windows-safe.
"""
from __future__ import annotations

import ipaddress
import socket

CGNAT = ipaddress.ip_network("100.64.0.0/10")      # Tailscale's range, among others
ULA = ipaddress.ip_network("fc00::/7")
RFC1918 = (ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("172.16.0.0/12"),
           ipaddress.ip_network("192.168.0.0/16"))


def primary_address() -> str:
    """The address of the interface with the default route ("" when there is none).

    Connecting a UDP socket sends no packets; it only makes the OS pick the source address it would use.
    """
    for family, target in ((socket.AF_INET, ("192.0.2.1", 80)), (socket.AF_INET6, ("2001:db8::1", 80))):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                s.connect(target)
                addr = s.getsockname()[0]
        except OSError:
            continue
        if addr and not ipaddress.ip_address(addr.split("%", 1)[0]).is_unspecified:
            return addr
    return ""


def candidate_addresses() -> list[str]:
    """Private addresses this machine seems to have (best effort, for choosing an interface)."""
    found: list[str] = []
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None)
    except OSError:
        infos = []
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        if addr not in found and is_private(addr):
            found.append(addr)
    primary = primary_address()
    if primary and is_private(primary) and primary not in found:
        found.insert(0, primary)
    return found


def is_private(address: str) -> bool:
    """RFC 1918, link-local or IPv6 unique-local (not loopback, not CGNAT, not public)."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.is_loopback or ip.is_unspecified:
        return False
    if ip.version == 4:
        return any(ip in net for net in RFC1918) or ip.is_link_local
    return ip in ULA or ip.is_link_local


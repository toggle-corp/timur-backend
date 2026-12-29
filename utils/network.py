import ipaddress
from collections.abc import Iterable

from django.core.exceptions import ImproperlyConfigured

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_networks(values: Iterable[str], setting_name: str) -> tuple[IPNetwork, ...]:
    """
    Parse IPs and CIDRs (a bare IP is a single-address network). Host bits set in a CIDR are an error.
    Raises ImproperlyConfigured naming `setting_name` for an invalid value.
    """
    networks: list[IPNetwork] = []
    for value in values:
        try:
            networks.append(ipaddress.ip_network(value.strip(), strict=True))
        except ValueError as error:
            raise ImproperlyConfigured(f"{setting_name}: invalid IP network {value!r}: {error}") from error
    return tuple(networks)


def parse_ip_address(value: str | None) -> IPAddress | None:
    """
    Parse a bare IP address (no port, no brackets). An IPv4-mapped IPv6 address (::ffff:a.b.c.d) is returned as IPv4.
    Returns None for anything else.
    """
    if not value:
        return None
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def in_networks(address: IPAddress, networks: Iterable[IPNetwork]) -> bool:
    return any(address in network for network in networks)

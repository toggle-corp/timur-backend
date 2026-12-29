import ipaddress

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory, SimpleTestCase, override_settings

from apps.api_token.auth import get_client_ip, resolve_client_ip
from utils.network import parse_ip_address, parse_networks

INGRESS_POD = "198.51.100.20"
EDGE_PROXY = "192.0.2.10"
CLIENT = "203.0.113.5"
SPOOFED = "203.0.113.66"

TRUSTED = parse_networks(["198.51.100.0/24", EDGE_PROXY], "TRUSTED_PROXY_NETWORKS")


@pytest.mark.parametrize(
    ("remote_addr", "forwarded_for", "expected"),
    [
        # Untrusted peer: X-Forwarded-For is ignored
        (CLIENT, SPOOFED, CLIENT),
        (CLIENT, f"{SPOOFED}, {EDGE_PROXY}", CLIENT),
        (CLIENT, None, CLIENT),
        # Trusted peer: walk from the right past trusted hops
        (INGRESS_POD, f"{CLIENT}, {EDGE_PROXY}", CLIENT),
        (INGRESS_POD, f"{SPOOFED}, {CLIENT}, {EDGE_PROXY}", CLIENT),
        (INGRESS_POD, f"{CLIENT},{EDGE_PROXY}", CLIENT),
        (INGRESS_POD, CLIENT, CLIENT),
        (INGRESS_POD, f"unknown, {CLIENT}, {EDGE_PROXY}", CLIENT),
        # Only trusted hops
        (INGRESS_POD, EDGE_PROXY, None),
        (INGRESS_POD, f"{EDGE_PROXY}, 198.51.100.21", None),
        # Trusted peer without X-Forwarded-For
        (INGRESS_POD, None, None),
        (INGRESS_POD, "", None),
        # Malformed entry reached in the walk
        (INGRESS_POD, f"unknown, {EDGE_PROXY}", None),
        (INGRESS_POD, f"{CLIENT}, , {EDGE_PROXY}", None),
        (INGRESS_POD, f"{CLIENT}, {EDGE_PROXY},", None),
        (INGRESS_POD, "203.0.113.5:443", None),
        (INGRESS_POD, f"203.0.113.5:443, {EDGE_PROXY}", None),
        (INGRESS_POD, "[2001:db8::5]", None),
        # Missing or malformed peer
        (None, CLIENT, None),
        ("", CLIENT, None),
        ("unknown", CLIENT, None),
        ("203.0.113.5:443", None, None),
        # IPv6 client
        (INGRESS_POD, f"2001:db8::5, {EDGE_PROXY}", "2001:db8::5"),
        ("2001:db8::5", f"{SPOOFED}, {EDGE_PROXY}", "2001:db8::5"),
        (INGRESS_POD, f"2001:DB8:0:0::5, {EDGE_PROXY}", "2001:db8::5"),
        # IPv4-mapped IPv6 peer and entries
        (f"::ffff:{INGRESS_POD}", f"{CLIENT}, {EDGE_PROXY}", CLIENT),
        (INGRESS_POD, f"::ffff:{CLIENT}, ::ffff:{EDGE_PROXY}", CLIENT),
        (f"::ffff:{CLIENT}", None, CLIENT),
        (f"::ffff:{INGRESS_POD}", f"::ffff:{EDGE_PROXY}", None),
    ],
)
def test_resolve_client_ip(remote_addr: str | None, forwarded_for: str | None, expected: str | None):
    address = resolve_client_ip(remote_addr, forwarded_for, TRUSTED)
    assert (None if address is None else str(address)) == expected


def test_resolve_client_ip_without_trusted_proxies():
    assert resolve_client_ip(INGRESS_POD, f"{CLIENT}, {EDGE_PROXY}", ()) == ipaddress.ip_address(INGRESS_POD)


def test_parse_ip_address():
    assert parse_ip_address(CLIENT) == ipaddress.IPv4Address(CLIENT)
    assert parse_ip_address(f"::ffff:{CLIENT}") == ipaddress.IPv4Address(CLIENT)
    assert parse_ip_address("2001:db8::5") == ipaddress.IPv6Address("2001:db8::5")
    for value in [None, "", " ", "unknown", "203.0.113.5:443", "[2001:db8::5]", "203.0.113.256", f" {CLIENT}"]:
        assert parse_ip_address(value) is None, value


def test_parse_networks():
    assert parse_networks([], "TRUSTED_PROXY_NETWORKS") == ()
    assert parse_networks([" 198.51.100.0/24", "192.0.2.10 ", "2001:db8::/32"], "TRUSTED_PROXY_NETWORKS") == (
        ipaddress.ip_network("198.51.100.0/24"),
        ipaddress.ip_network("192.0.2.10/32"),
        ipaddress.ip_network("2001:db8::/32"),
    )


@pytest.mark.parametrize("value", ["198.51.100.1/24", "198.51.100.0/33", "not-a-network", "", "192.0.2.10:443"])
def test_parse_networks_rejects_invalid_values(value: str):
    with pytest.raises(ImproperlyConfigured, match="TRUSTED_PROXY_NETWORKS"):
        parse_networks(["192.0.2.10", value], "TRUSTED_PROXY_NETWORKS")


@override_settings(TRUSTED_PROXY_NETWORKS=TRUSTED)
class TestGetClientIp(SimpleTestCase):
    def _get_client_ip(self, **meta: str) -> str | None:
        request = RequestFactory().get("/")
        request.META.update(meta)
        return get_client_ip(request)

    def test_untrusted_peer_ignores_forwarded_for(self):
        assert self._get_client_ip(REMOTE_ADDR=CLIENT, HTTP_X_FORWARDED_FOR=SPOOFED) == CLIENT

    def test_proxy_chain(self):
        assert self._get_client_ip(REMOTE_ADDR=INGRESS_POD, HTTP_X_FORWARDED_FOR=f"{CLIENT}, {EDGE_PROXY}") == CLIENT

    def test_spoofed_left_entry_ignored(self):
        forwarded_for = f"{SPOOFED}, {CLIENT}, {EDGE_PROXY}"
        assert self._get_client_ip(REMOTE_ADDR=INGRESS_POD, HTTP_X_FORWARDED_FOR=forwarded_for) == CLIENT

    def test_fails_closed(self):
        assert self._get_client_ip(REMOTE_ADDR=INGRESS_POD) is None
        assert self._get_client_ip(REMOTE_ADDR=INGRESS_POD, HTTP_X_FORWARDED_FOR=EDGE_PROXY) is None
        for forwarded_for in ["unknown", "", f"203.0.113.5:443, {EDGE_PROXY}"]:
            assert self._get_client_ip(REMOTE_ADDR=INGRESS_POD, HTTP_X_FORWARDED_FOR=forwarded_for) is None, forwarded_for

    def test_ignores_other_forwarding_headers(self):
        assert self._get_client_ip(REMOTE_ADDR=INGRESS_POD, HTTP_X_REAL_IP=CLIENT, HTTP_FORWARDED=f"for={CLIENT}") is None

    def test_ipv6_and_ipv4_mapped(self):
        assert (
            self._get_client_ip(REMOTE_ADDR=INGRESS_POD, HTTP_X_FORWARDED_FOR=f"2001:db8::5, {EDGE_PROXY}") == "2001:db8::5"
        )
        assert (
            self._get_client_ip(REMOTE_ADDR=f"::ffff:{INGRESS_POD}", HTTP_X_FORWARDED_FOR=f"::ffff:{CLIENT}, {EDGE_PROXY}")
            == CLIENT
        )

    @override_settings(TRUSTED_PROXY_NETWORKS=())
    def test_no_trusted_proxies_returns_peer(self):
        # The ingress pod is then an untrusted peer: its address is returned, not the forwarded client
        assert self._get_client_ip(REMOTE_ADDR=INGRESS_POD, HTTP_X_FORWARDED_FOR=f"{CLIENT}, {EDGE_PROXY}") == INGRESS_POD

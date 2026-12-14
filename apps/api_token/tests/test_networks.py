import datetime

import pytest
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.api_token.models import ApiToken
from apps.api_token.networks import ApiTokenNetwork, get_alias_networks, is_network_allowed
from apps.user.factories import UserFactory
from main.tests import TestCase
from utils.network import parse_networks

OFFICE_NETWORKS = parse_networks(["192.0.2.0/25", "2001:db8:1::/48"], "API_TOKEN_OFFICE_NETWORKS")
# The edge proxy is inside the office network
EDGE_PROXY = "192.0.2.10"
TRUSTED_PROXY_NETWORKS = parse_networks(["198.51.100.0/24", EDGE_PROXY], "TRUSTED_PROXY_NETWORKS")

OFFICE = [ApiTokenNetwork.OFFICE.value]


@pytest.mark.parametrize(
    ("allowed_networks", "client_ip", "expected"),
    [
        # Any network
        ([], "203.0.113.9", True),
        ([], None, True),
        # Office
        (OFFICE, "192.0.2.50", True),
        (OFFICE, "2001:db8:1::5", True),
        (OFFICE, "::ffff:192.0.2.50", True),
        (OFFICE, "192.0.2.200", False),
        (OFFICE, "203.0.113.9", False),
        (OFFICE, "2001:db8:2::5", False),
        # Unknown client IP
        (OFFICE, None, False),
        (OFFICE, "", False),
        (OFFICE, "unknown", False),
        # A trusted proxy is never the office, even inside the office network
        (OFFICE, EDGE_PROXY, False),
        (OFFICE, "198.51.100.20", False),
        # Unknown alias matches nothing
        (["elsewhere"], "192.0.2.50", False),
        (["elsewhere", *OFFICE], "192.0.2.50", True),
    ],
)
def test_is_network_allowed(allowed_networks: list[str], client_ip: str | None, expected: bool):
    with override_settings(API_TOKEN_OFFICE_NETWORKS=OFFICE_NETWORKS, TRUSTED_PROXY_NETWORKS=TRUSTED_PROXY_NETWORKS):
        assert is_network_allowed(allowed_networks, client_ip) is expected


class TestNetworkSettings(SimpleTestCase):
    @override_settings(API_TOKEN_OFFICE_NETWORKS=OFFICE_NETWORKS, TRUSTED_PROXY_NETWORKS=())
    def test_without_trusted_proxies_office_is_denied(self):
        assert is_network_allowed(OFFICE, "192.0.2.50") is False
        assert is_network_allowed([], "192.0.2.50") is True

    @override_settings(API_TOKEN_OFFICE_NETWORKS=(), TRUSTED_PROXY_NETWORKS=TRUSTED_PROXY_NETWORKS)
    def test_empty_office_setting_matches_nothing(self):
        assert get_alias_networks(ApiTokenNetwork.OFFICE) == ()
        assert is_network_allowed(OFFICE, "192.0.2.50") is False

    def test_alias_networks_are_read_from_settings_at_call_time(self):
        with override_settings(API_TOKEN_OFFICE_NETWORKS=OFFICE_NETWORKS):
            assert get_alias_networks(ApiTokenNetwork.OFFICE) == OFFICE_NETWORKS
        other = parse_networks(["198.51.100.128/25"], "API_TOKEN_OFFICE_NETWORKS")
        with override_settings(API_TOKEN_OFFICE_NETWORKS=other):
            assert get_alias_networks(ApiTokenNetwork.OFFICE) == other
        assert get_alias_networks("elsewhere") == ()


class TestAllowedNetworksDefault(TestCase):
    def test_new_token_defaults_to_office(self):
        token = ApiToken(
            user=UserFactory.create(),
            name="default",
            scopes=["my_time_entry:read"],
            expires_at=timezone.now() + datetime.timedelta(days=1),
        )
        token.set_secret(ApiToken.generate_secret())
        token.save()
        token.refresh_from_db()
        assert token.allowed_networks == ["office"]
        # Each token gets its own list
        assert ApiToken().allowed_networks is not ApiToken().allowed_networks

    @override_settings(API_TOKEN_OFFICE_NETWORKS=OFFICE_NETWORKS, TRUSTED_PROXY_NETWORKS=TRUSTED_PROXY_NETWORKS)
    def test_model_method(self):
        assert ApiToken(allowed_networks=OFFICE).is_network_allowed("192.0.2.50") is True
        assert ApiToken(allowed_networks=OFFICE).is_network_allowed("203.0.113.9") is False
        assert ApiToken(allowed_networks=[]).is_network_allowed("203.0.113.9") is True

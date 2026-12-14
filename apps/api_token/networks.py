import typing
from collections.abc import Iterable

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from utils.network import IPNetwork, in_networks, parse_ip_address


class ApiTokenNetwork(models.TextChoices):
    """
    Network aliases a token can be limited to. Tokens store the alias; its CIDRs come from settings on every request.
    """

    OFFICE = "office", _("Office network")


# Alias -> name of the setting with its networks (parsed with `utils.network.parse_networks`)
ALIAS_NETWORK_SETTINGS: dict[str, str] = {
    ApiTokenNetwork.OFFICE: "API_TOKEN_OFFICE_NETWORKS",
}


def default_allowed_networks() -> list[str]:
    return [ApiTokenNetwork.OFFICE.value]


def get_alias_networks(alias: str) -> tuple[IPNetwork, ...]:
    """
    The networks of an alias, read from settings at call time. An unknown alias has none.
    """
    setting_name = ALIAS_NETWORK_SETTINGS.get(alias)
    if setting_name is None:
        return ()
    return typing.cast("tuple[IPNetwork, ...]", getattr(settings, setting_name))


def is_network_allowed(allowed_networks: Iterable[str], client_ip: str | None) -> bool:
    """
    Whether a token limited to `allowed_networks` can be used from `client_ip` (see `get_client_ip`). Fails closed.

    No aliases: any network. Otherwise the client IP must be known, `settings.TRUSTED_PROXY_NETWORKS` must be set (the
    client IP can't be told apart from a proxy without it), the client IP must not be a trusted proxy, and it must be
    inside the networks of at least one alias. An alias whose setting is empty matches nothing.
    """
    aliases = list(allowed_networks)
    if not aliases:
        return True
    address = parse_ip_address(client_ip)
    if address is None:
        return False
    trusted = typing.cast("tuple[IPNetwork, ...]", settings.TRUSTED_PROXY_NETWORKS)
    if not trusted or in_networks(address, trusted):
        return False
    return any(in_networks(address, get_alias_networks(alias)) for alias in aliases)

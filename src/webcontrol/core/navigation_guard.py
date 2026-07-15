"""Restrict where the browser may be pointed.

Two distinct problems, both of which are trivially exploitable without this:

  1. **`javascript:` and `data:` URLs.** `navigate("javascript:...")` is arbitrary script
     execution that bypasses the execute_js taint checks entirely.

  2. **The vault's own web interface.** The browser is a real browser sitting on loopback.
     `navigate("http://127.0.0.1:7717/ui/credentials")` followed by `screenshot()` is the
     most direct attack on this whole system. The vault's master-password gate is the real
     defence, but there is no reason to let the browser knock on the door at all.
"""

import ipaddress
from urllib.parse import urlsplit

from webcontrol.config import Settings
from webcontrol.core.errors import NavigationError

ALLOWED_SCHEMES = frozenset({"http", "https"})


def check_navigation(url: str, settings: Settings) -> None:
    """Raise NavigationError if the browser must not be sent to this URL."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()

    if scheme not in ALLOWED_SCHEMES:
        raise NavigationError(
            f"refusing to navigate to a '{scheme}:' URL — only http and https are allowed. "
            f"A javascript: or data: URL is script execution by another name."
        )

    host = (parts.hostname or "").lower()
    if not host:
        raise NavigationError(f"refusing to navigate to {url!r}: it has no host")

    if settings.vault_enabled and _is_vault_host(host, parts.port, settings):
        raise NavigationError(
            "refusing to navigate to the credential vault's own interface. The browser is "
            "driven by an agent that must never be able to read the vault's UI."
        )

    if settings.allow_private_navigation:
        return

    if _is_private(host):
        raise NavigationError(
            f"refusing to navigate to the private address {host!r}. Set "
            f"WC_ALLOW_PRIVATE_NAVIGATION=true if you are deliberately testing against a "
            f"local site."
        )


def _is_vault_host(host: str, port: int | None, settings: Settings) -> bool:
    vault = urlsplit(settings.vault_base_url)
    vault_host = (vault.hostname or "").lower()
    if host != vault_host:
        return False
    # Same host: block the vault's port specifically, and treat "no port given" as a match
    # too, since the default could resolve to it.
    return port is None or port == (vault.port or 80)


def _is_private(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        # A hostname. Only the reserved local names are refused; we do not resolve it,
        # because resolving attacker-controlled names is its own problem (and a name can
        # rebind to 127.0.0.1 after we check it — DNS rebinding is not solvable here, which
        # is why the vault also refuses non-loopback callers and demands a client token).
        return host in {"localhost", "localhost.localdomain"} or host.endswith(".local")

    return (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
    )

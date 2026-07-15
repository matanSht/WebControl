"""Where the browser may and may not be pointed.

Without these checks, two attacks are trivial:
  - `navigate("javascript:...")` is arbitrary script execution that never touches the
    execute_js taint tracking.
  - `navigate("http://127.0.0.1:7717/ui/credentials")` + `screenshot()` points the browser
    at the vault's own web interface.
"""

import pytest

from webcontrol.config import Settings
from webcontrol.core.errors import NavigationError
from webcontrol.core.navigation_guard import check_navigation


def _settings(**kw: object) -> Settings:
    base: dict[str, object] = {
        "vault_enabled": True,
        "vault_base_url": "http://127.0.0.1:7717",
        "vault_client_id": "x",
        "vault_client_token": "y",
        "allow_private_navigation": False,
    }
    return Settings(**{**base, **kw})  # type: ignore[arg-type]


class TestSchemes:
    @pytest.mark.parametrize(
        "url",
        [
            "javascript:document.title=document.querySelector('#pw').value",
            "data:text/html,<script>alert(1)</script>",
            "file:///etc/passwd",
        ],
    )
    def test_non_http_schemes_are_refused(self, url: str) -> None:
        with pytest.raises(NavigationError):
            check_navigation(url, _settings())

    def test_http_and_https_are_allowed(self) -> None:
        check_navigation("https://github.com/login", _settings())
        check_navigation("http://example.com", _settings())


class TestVaultHost:
    """The most direct attack on this system: browse to the vault's own UI and screenshot it."""

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:7717/ui/credentials",
            "http://127.0.0.1:7717/api/v1/redeem",
        ],
    )
    def test_the_vaults_own_interface_is_refused(self, url: str) -> None:
        with pytest.raises(NavigationError, match="credential vault"):
            check_navigation(url, _settings())

    def test_it_is_still_refused_when_private_navigation_is_allowed(self) -> None:
        """Enabling local testing must not accidentally open the vault to the browser."""
        with pytest.raises(NavigationError, match="credential vault"):
            check_navigation(
                "http://127.0.0.1:7717/ui/credentials",
                _settings(allow_private_navigation=True),
            )


class TestPrivateAddresses:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:8080/admin",
            "http://192.168.1.1/",
            "http://10.0.0.5/",
            "http://169.254.169.254/latest/meta-data/",  # cloud metadata
            "http://localhost:3000/",
        ],
    )
    def test_private_addresses_are_refused_by_default(self, url: str) -> None:
        with pytest.raises(NavigationError):
            check_navigation(url, _settings())

    def test_they_are_allowed_when_explicitly_enabled(self) -> None:
        check_navigation("http://127.0.0.1:8080/admin", _settings(allow_private_navigation=True))

    def test_public_addresses_are_always_fine(self) -> None:
        check_navigation("https://github.com/login", _settings())

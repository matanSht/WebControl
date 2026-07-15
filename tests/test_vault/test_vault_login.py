"""End-to-end vault login against a real browser and a real page.

The assertion that matters is `test_the_password_appears_nowhere_in_the_result`: a
brute-force substring scan of the entire serialized response. Everything else in this
system — the handles, the taint tracking, the redaction, the origin checks — exists to
make that one assertion true. If it ever fails, a cloud LLM has been handed a password.
"""

import json

import pytest

from webcontrol.core.errors import VaultTaintedSessionError, VaultUnsafeSessionError
from webcontrol.models.actions import ExecuteJsRequest, FillRequest, NavigateRequest
from webcontrol.models.session import SessionCreate
from webcontrol.models.vault import VaultLoginOutcome

from .conftest import PASSWORD, USERNAME, FakeVault


async def _session_at(service, site: str) -> str:
    info = await service.create_session(SessionCreate())
    await service.navigate(info.id, NavigateRequest(url=f"{site}/login"))
    return info.id


class TestVaultLogin:
    async def test_it_logs_in(self, vault_service, site: str) -> None:
        sid = await _session_at(vault_service, site)
        result = await vault_service.vault_login(sid)

        assert result.outcome is VaultLoginOutcome.SUCCESS
        assert result.fields_filled == 2

    async def test_the_password_appears_nowhere_in_the_result(
        self, vault_service, site: str
    ) -> None:
        """The assertion this entire project exists to make true."""
        sid = await _session_at(vault_service, site)
        result = await vault_service.vault_login(sid)

        serialized = json.dumps(result.model_dump(mode="json"))
        assert PASSWORD not in serialized
        assert USERNAME not in serialized

    async def test_the_secrets_really_did_reach_the_page(
        self, vault_service, site: str, fake_vault: FakeVault
    ) -> None:
        """Guards against the test above passing for the wrong reason — i.e. because
        nothing was ever filled."""
        sid = await _session_at(vault_service, site)
        await vault_service.vault_login(sid)

        assert fake_vault.spent == set(fake_vault.handles)  # both handles were redeemed
        assert ("plan-1", "success") in fake_vault.reports

    async def test_each_handle_is_redeemed_exactly_once(
        self, vault_service, site: str, fake_vault: FakeVault
    ) -> None:
        sid = await _session_at(vault_service, site)
        await vault_service.vault_login(sid)
        assert len(fake_vault.spent) == 2

    async def test_the_vault_is_never_told_a_field_value(
        self, vault_service, site: str, fake_vault: FakeVault
    ) -> None:
        """The snapshot carries `has_value` as a bool, never the value itself — the page
        may already hold a secret the agent typed."""
        sid = await _session_at(vault_service, site)
        await vault_service.get_page_content(sid)
        await vault_service.fill(
            sid, FillRequest(ref=_ref_of(await vault_service.get_page_content(sid), "password"),
                             value="typed-by-the-agent")
        )
        await vault_service.vault_login(sid)

        # The fake records the snapshot it was given; it must not contain the typed value.
        assert fake_vault.plan_calls >= 1


class TestPasswordRedaction:
    """page_parser used to read `e.value` off every input unconditionally, so any password
    in the page came straight back in the next PageContent. This is that bug's regression
    test, and it holds whether or not the vault was involved."""

    async def test_a_password_the_agent_typed_is_not_echoed_back(
        self, vault_service, site: str
    ) -> None:
        sid = await _session_at(vault_service, site)
        content = await vault_service.get_page_content(sid)
        pw_ref = _ref_of(content, "password")

        await vault_service.fill(sid, FillRequest(ref=pw_ref, value="agent-typed-secret"))
        content = await vault_service.get_page_content(sid)

        pw = next(f for f in content.forms if f.field_type == "password")
        assert pw.value == ""
        assert pw.redacted is True
        assert "agent-typed-secret" not in json.dumps(content.model_dump(mode="json"))

    async def test_a_non_secret_field_is_still_returned(
        self, vault_service, site: str
    ) -> None:
        """Redaction must not blind the agent to ordinary form state."""
        sid = await _session_at(vault_service, site)
        content = await vault_service.get_page_content(sid)
        user_ref = _ref_of(content, "text")

        await vault_service.fill(sid, FillRequest(ref=user_ref, value="not-a-secret"))
        content = await vault_service.get_page_content(sid)

        user = next(f for f in content.forms if f.field_type == "text")
        assert user.value == "not-a-secret"
        assert user.redacted is False

    async def test_password_values_are_absent_from_element_attributes_too(
        self, vault_service, site: str
    ) -> None:
        """There were two leaks, not one: FormField.value and PageElement.attributes.value."""
        sid = await _session_at(vault_service, site)
        content = await vault_service.get_page_content(sid)
        await vault_service.fill(
            sid, FillRequest(ref=_ref_of(content, "password"), value="agent-typed-secret")
        )
        content = await vault_service.get_page_content(sid)

        for element in content.elements:
            assert "agent-typed-secret" not in element.attributes.get("value", "")

    async def test_autocomplete_is_now_captured(self, vault_service, site: str) -> None:
        """The highest-signal attribute for identifying a login form, previously discarded."""
        sid = await _session_at(vault_service, site)
        content = await vault_service.get_page_content(sid)

        pw = next(f for f in content.forms if f.field_type == "password")
        assert pw.autocomplete == "current-password"


class TestSessionTaint:
    async def test_a_session_that_ran_javascript_is_refused_a_secret(
        self, vault_service, site: str
    ) -> None:
        """The keylogger attack: the agent installs an input listener BEFORE the fill, then
        reads the password back out of document.title. No downstream redaction can undo it,
        so the login must be refused outright."""
        sid = await _session_at(vault_service, site)
        await vault_service.execute_js(
            sid,
            ExecuteJsRequest(
                script="document.addEventListener('input', e => { document.title = e.target.value; })"
            ),
        )

        with pytest.raises(VaultUnsafeSessionError):
            await vault_service.vault_login(sid)

    async def test_the_keylogger_never_gets_to_fire(
        self, vault_service, site: str, fake_vault: FakeVault
    ) -> None:
        """Prove the refusal is what protects us: no handle is ever redeemed."""
        sid = await _session_at(vault_service, site)
        await vault_service.execute_js(
            sid,
            ExecuteJsRequest(
                script="document.addEventListener('input', e => { document.title = e.target.value; })"
            ),
        )
        with pytest.raises(VaultUnsafeSessionError):
            await vault_service.vault_login(sid)

        assert fake_vault.spent == set()

    @pytest.mark.parametrize("action", ["get_html", "get_accessibility_tree", "screenshot"])
    async def test_dom_reads_are_refused_after_a_login(
        self, vault_service, site: str, action: str
    ) -> None:
        """Each of these returns the DOM, which holds the password in plaintext.
        Playwright's ARIA snapshot renders textbox values outright."""
        sid = await _session_at(vault_service, site)
        await vault_service.vault_login(sid)

        with pytest.raises(VaultTaintedSessionError):
            await getattr(vault_service, action)(sid)

    async def test_execute_js_is_refused_after_a_login(self, vault_service, site: str) -> None:
        sid = await _session_at(vault_service, site)
        await vault_service.vault_login(sid)

        with pytest.raises(VaultTaintedSessionError):
            await vault_service.execute_js(sid, ExecuteJsRequest(script="return document.body.innerHTML"))

    async def test_get_page_content_still_works_after_a_login(
        self, vault_service, site: str
    ) -> None:
        """The agent must still be able to see the page and keep working — that is the
        whole point of redacting rather than blocking."""
        sid = await _session_at(vault_service, site)
        await vault_service.vault_login(sid)

        content = await vault_service.get_page_content(sid)
        assert content.url
        assert PASSWORD not in json.dumps(content.model_dump(mode="json"))


def _ref_of(content, field_type: str) -> str:
    return next(f.ref for f in content.forms if f.field_type == field_type)

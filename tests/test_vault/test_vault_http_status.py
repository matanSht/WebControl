"""Vault-policy refusals must surface as a clean 4xx over HTTP, not FastAPI's default 500.

`_guard_tainted()` and friends raise VaultError subclasses that are exercised at the core
level in test_vault_login.py. These tests hit the same flows through the REST API to prove
api/app.py's exception handlers actually map them to the intended status codes.
"""

import pytest

from .conftest import FakeVault


async def _create_and_navigate(client, site: str) -> str:
    resp = await client.post("/api/v1/sessions", json={})
    session_id = resp.json()["id"]
    resp = await client.post(
        f"/api/v1/sessions/{session_id}/navigate", json={"url": f"{site}/login"}
    )
    assert resp.status_code == 200
    return session_id


class TestVaultHttpStatus:
    @pytest.mark.parametrize("action_path", ["html", "accessibility", "screenshot"])
    async def test_dom_read_after_login_returns_409(
        self, vault_client, site: str, action_path: str
    ) -> None:
        session_id = await _create_and_navigate(vault_client, site)
        login_resp = await vault_client.post(f"/api/v1/sessions/{session_id}/vault-login", json={})
        assert login_resp.status_code == 200

        resp = await vault_client.get(f"/api/v1/sessions/{session_id}/{action_path}")
        assert resp.status_code == 409
        assert "error" in resp.json()

    async def test_login_after_execute_js_returns_409(self, vault_client, site: str) -> None:
        session_id = await _create_and_navigate(vault_client, site)
        await vault_client.post(
            f"/api/v1/sessions/{session_id}/execute-js",
            json={"script": "return document.title"},
        )

        resp = await vault_client.post(f"/api/v1/sessions/{session_id}/vault-login", json={})
        assert resp.status_code == 409
        assert "error" in resp.json()

    async def test_denied_handle_returns_403(
        self, vault_client, site: str, fake_vault: FakeVault, monkeypatch
    ) -> None:
        from webcontrol.core.errors import VaultDeniedError

        async def _always_denied(**kwargs):
            raise VaultDeniedError("the vault refused this request (401)")

        monkeypatch.setattr(fake_vault, "redeem", _always_denied)
        session_id = await _create_and_navigate(vault_client, site)

        resp = await vault_client.post(f"/api/v1/sessions/{session_id}/vault-login", json={})
        assert resp.status_code == 403
        assert "error" in resp.json()

    async def test_plan_referencing_unknown_field_returns_502(
        self, vault_client, site: str, fake_vault: FakeVault, monkeypatch
    ) -> None:
        """A plan step whose field_id is absent from our own page snapshot is a bug/attack
        signal (vault_login.py:_execute) that raises a bare VaultError — a 502 upstream
        problem, not a 500."""
        original_plan = fake_vault.plan

        async def _mismatched_plan(snapshot, **kwargs):
            resp = await original_plan(snapshot, **kwargs)
            if resp.plan is not None:
                resp.plan.steps[0].field_id = "field-not-on-the-page"
            return resp

        monkeypatch.setattr(fake_vault, "plan", _mismatched_plan)
        session_id = await _create_and_navigate(vault_client, site)

        resp = await vault_client.post(f"/api/v1/sessions/{session_id}/vault-login", json={})
        assert resp.status_code == 502
        assert "error" in resp.json()

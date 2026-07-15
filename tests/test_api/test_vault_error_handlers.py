import pytest


@pytest.mark.asyncio
async def test_vault_login_without_vault_configured_returns_503(client):
    resp = await client.post(
        "/api/v1/sessions/nonexistent/vault-login", json={"credential_hint": None}
    )
    assert resp.status_code == 503
    assert "error" in resp.json()

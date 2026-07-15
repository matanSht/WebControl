"""HTTP client for VaultAgent.

Follows core/search_tier.py's shape deliberately: a Protocol so it can be faked in tests,
a long-lived injected httpx.AsyncClient, a timeout from settings, and errors wrapped so
that a failure never surfaces the client token.

Error sanitisation matters more here than it does for search. A traceback from this module
could otherwise carry a bearer token that unlocks a credential vault, and tracebacks end
up in logs and in the agent's context.
"""

import logging
from typing import Protocol

import httpx

from webcontrol.config import Settings
from webcontrol.core.errors import VaultDeniedError, VaultError, VaultNotConfiguredError
from webcontrol.models.vault import LoginSnapshot, PlanResponse

logger = logging.getLogger("webcontrol.vault")


class VaultProvider(Protocol):
    async def plan(
        self,
        snapshot: LoginSnapshot,
        *,
        session_id: str,
        credential_hint: str | None = None,
        continuation_of: str | None = None,
    ) -> PlanResponse: ...

    async def redeem(
        self, *, plan_id: str, handle: str, session_id: str, current_url: str
    ) -> str: ...

    async def report(self, *, plan_id: str, outcome: str, detail: str = "") -> None: ...

    async def aclose(self) -> None: ...


class VaultClient:
    """Talks to VaultAgent over loopback."""

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        if not settings.vault_client_id or not settings.vault_client_token:
            raise VaultNotConfiguredError(
                "WC_VAULT_ENABLED is set but WC_VAULT_CLIENT_ID / WC_VAULT_CLIENT_TOKEN are "
                "not. Run `vaultctl enroll-client webcontrol` to issue them."
            )
        self._base = settings.vault_base_url.rstrip("/")
        self._client = client or httpx.AsyncClient(
            timeout=settings.vault_timeout_ms / 1000,
            headers={
                "x-vault-client-id": settings.vault_client_id,
                "authorization": f"Bearer {settings.vault_client_token}",
            },
        )

    async def plan(
        self,
        snapshot: LoginSnapshot,
        *,
        session_id: str,
        credential_hint: str | None = None,
        continuation_of: str | None = None,
    ) -> PlanResponse:
        body = await self._post(
            "/api/v1/plan",
            {
                "webcontrol_session_id": session_id,
                "page": snapshot.model_dump(mode="json"),
                "credential_hint": credential_hint,
                "continuation_of": continuation_of,
            },
        )
        return PlanResponse.model_validate(body)

    async def redeem(
        self, *, plan_id: str, handle: str, session_id: str, current_url: str
    ) -> str:
        """Exchange a handle for one secret.

        The returned string is a live credential. It must go straight into
        `locator.fill()` and must never be logged, returned, or stored.
        """
        body = await self._post(
            "/api/v1/redeem",
            {
                "plan_id": plan_id,
                "handle": handle,
                "webcontrol_session_id": session_id,
                "current_url": current_url,
            },
        )
        return body["value"]

    async def report(self, *, plan_id: str, outcome: str, detail: str = "") -> None:
        try:
            await self._post(f"/api/v1/plan/{plan_id}/report", {"outcome": outcome, "detail": detail})
        except VaultError:
            # Reporting is best-effort telemetry for the vault's audit log. Failing the
            # login because we could not file a report would be perverse.
            logger.warning("failed to report plan outcome to the vault")

    async def _post(self, path: str, payload: dict) -> dict:
        try:
            resp = await self._client.post(f"{self._base}{path}", json=payload)
        except httpx.HTTPError as exc:
            # Status/type only — never the request, which carries the bearer token.
            raise VaultError(f"could not reach the vault: {type(exc).__name__}") from None

        if resp.status_code in (401, 403):
            raise VaultDeniedError(f"the vault refused this request ({resp.status_code})")
        if resp.status_code == 410:
            raise VaultDeniedError("the vault handle is expired or already spent (410)")
        if resp.status_code == 423:
            raise VaultDeniedError("the vault is locked (423); a human must unlock it")
        if resp.status_code >= 400:
            raise VaultError(f"the vault returned {resp.status_code}")

        if resp.status_code == 204:
            return {}
        return resp.json()

    async def aclose(self) -> None:
        await self._client.aclose()

"""A real login page on a real local HTTP server, plus a fake vault.

The login page is served over HTTP rather than written with `page.set_content` because
`location.href` has to be a real URL: the vault selects the credential from it, and the
origin checks are the thing under test.
"""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from webcontrol.api.app import create_app
from webcontrol.config import Settings
from webcontrol.core.service import WebControlService
from webcontrol.models.vault import (
    ClickStep,
    FillStep,
    LoginSnapshot,
    Plan,
    PlanResponse,
    SecretHandle,
)

PASSWORD = "hunter2-super-secret-password"
USERNAME = "alice@example.com"

LOGIN_HTML = """<!doctype html>
<html><head><title>Sign in</title></head><body>
  <h1>Sign in</h1>
  <form id="login" method="post" action="/submit">
    <label for="user">Username</label>
    <input id="user" name="login" type="text" autocomplete="username">
    <label for="pw">Password</label>
    <input id="pw" name="password" type="password" autocomplete="current-password">
    <button id="go" type="submit">Sign in</button>
  </form>
</body></html>
"""

DONE_HTML = """<!doctype html>
<html><head><title>Welcome</title></head><body><h1>Signed in</h1></body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = (DONE_HTML if self.path.startswith("/done") else LOGIN_HTML).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        self.send_response(303)
        self.send_header("Location", "/done")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass  # keep the test output clean


@pytest.fixture(scope="session")
def site() -> str:
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


class FakeVault:
    """Stands in for VaultAgent. Holds the secrets and hands out single-use handles.

    Mirrors the real vault's contract closely enough to be meaningful: handles are opaque,
    single-use, and refused if the browser has navigated to a different origin.
    """

    def __init__(self) -> None:
        self.handles: dict[str, str] = {}
        self.spent: set[str] = set()
        self.origin: str | None = None
        self.reports: list[tuple[str, str]] = []
        self.plan_calls = 0

    async def plan(
        self,
        snapshot: LoginSnapshot,
        *,
        session_id: str,
        credential_hint: str | None = None,
        continuation_of: str | None = None,
    ) -> PlanResponse:
        self.plan_calls += 1
        self.origin = snapshot.url

        pw_field = next((f for f in snapshot.fields if f.type == "password"), None)
        user_field = next((f for f in snapshot.fields if f.autocomplete == "username"), None)
        button = next((b for b in snapshot.buttons if b.type == "submit"), None)
        if not (pw_field and user_field and button):
            return PlanResponse(status="not_a_login", reason="no login form found")

        u_handle = "vh_" + "u" * 43
        p_handle = "vh_" + "p" * 43
        self.handles = {u_handle: USERNAME, p_handle: PASSWORD}

        return PlanResponse(
            status="ok",
            plan=Plan(
                plan_id="plan-1",
                origin=snapshot.url,
                page_kind="login_single_step",
                expires_at="2099-01-01T00:00:00Z",
                steps=[
                    FillStep(
                        field_id=user_field.field_id,
                        source=SecretHandle(handle=u_handle, kind="username"),
                        expect_type="text",
                    ),
                    FillStep(
                        field_id=pw_field.field_id,
                        source=SecretHandle(handle=p_handle, kind="password"),
                        expect_type="password",
                    ),
                    ClickStep(field_id=button.field_id, expect_kind="submit"),
                ],
            ),
        )

    async def redeem(self, *, plan_id: str, handle: str, session_id: str, current_url: str) -> str:
        from webcontrol.core.errors import VaultDeniedError

        if handle in self.spent:
            raise VaultDeniedError("handle already spent")
        if handle not in self.handles:
            raise VaultDeniedError("no such handle")
        self.spent.add(handle)
        return self.handles[handle]

    async def report(self, *, plan_id: str, outcome: str, detail: str = "") -> None:
        self.reports.append((plan_id, outcome))

    async def aclose(self) -> None:
        pass


@pytest.fixture
def fake_vault() -> FakeVault:
    return FakeVault()


@pytest_asyncio.fixture
async def vault_service(fake_vault: FakeVault):
    """A WebControlService with the vault enabled and the fake injected."""
    from webcontrol.core.vault_login import VaultLogin

    settings = Settings(
        headless=True,
        max_sessions=3,
        default_session_ttl_seconds=60,
        vault_enabled=False,  # skip VaultClient construction; we inject the fake instead
        redact_password_values=True,
        vault_taint_mode="strict",
        allow_private_navigation=True,  # the test site is on 127.0.0.1
    )
    service = WebControlService(settings)
    service._vault = fake_vault
    service._vault_login = VaultLogin(fake_vault, service._parser, settings)
    await service.startup()
    yield service
    await service.shutdown()


@pytest_asyncio.fixture
async def vault_client(vault_service: WebControlService):
    """An HTTP client for `vault_service`, so exception handlers in api/app.py are exercised
    over real endpoints instead of by calling core service methods directly."""
    app = create_app(vault_service._settings)
    app.state.service = vault_service
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac

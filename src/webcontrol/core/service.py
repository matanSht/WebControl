from datetime import UTC, datetime, timezone

from webcontrol.config import Settings
from webcontrol.core.action_executor import ActionExecutor
from webcontrol.core.browser_manager import BrowserManager
from webcontrol.core.errors import SearchNotConfiguredError, VaultNotConfiguredError
from webcontrol.core.navigation_escalation import NavigationEscalator
from webcontrol.core.page_parser import PageParser
from webcontrol.core.search_tier import SearchTier
from webcontrol.core.session_manager import SessionManager
from webcontrol.core.vault_login import VaultLogin
from webcontrol.core.vault_tier import VaultClient, VaultProvider
from webcontrol.models.actions import (
    ClickRequest,
    ExecuteJsRequest,
    ExtractRequest,
    FillRequest,
    NavigateRequest,
    NetworkCaptureRequest,
    SelectRequest,
    SubmitRequest,
)
from webcontrol.models.page import PageContent
from webcontrol.models.responses import (
    AccessibilityResult,
    ActionResult,
    ExtractResult,
    HtmlResult,
    NetworkCaptureResult,
    NetworkCaptureStatus,
    ScreenshotResult,
)
from webcontrol.models.search import SearchRequest, SearchResult
from webcontrol.models.session import SessionCreate, SessionInfo
from webcontrol.models.vault import VaultLoginResult


class WebControlService:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._browser_manager = BrowserManager(settings)
        self._session_manager = SessionManager(self._browser_manager, settings)
        self._parser = PageParser(settings)
        self._executor = ActionExecutor(self._parser, settings)
        # Tier S is built eagerly so a missing key fails fast at startup.
        self._search_tier: SearchTier | None = (
            SearchTier(settings) if settings.search_tier_enabled else None
        )
        self._escalator = NavigationEscalator(
            self._executor, self._session_manager, settings, self._search_tier
        )
        # Built eagerly, like the search tier, so missing credentials fail at startup
        # rather than in the middle of somebody's login.
        self._vault: VaultProvider | None = (
            VaultClient(settings) if settings.vault_enabled else None
        )
        self._vault_login = (
            VaultLogin(self._vault, self._parser, settings) if self._vault else None
        )

    async def startup(self) -> None:
        await self._browser_manager.startup()
        await self._session_manager.start_cleanup_loop()

    async def shutdown(self) -> None:
        await self._session_manager.stop_cleanup_loop()
        await self._session_manager.close_all()
        await self._browser_manager.shutdown()
        if self._search_tier is not None:
            await self._search_tier.aclose()
        if self._vault is not None:
            await self._vault.aclose()

    async def vault_login(
        self, session_id: str, credential_hint: str | None = None
    ) -> VaultLoginResult:
        """Log in using a stored credential. No password is ever returned to the caller.

        The session lock is held for the whole login: nothing else may touch this browser
        while a credential is being typed into it.
        """
        if self._vault_login is None:
            raise VaultNotConfiguredError(
                "the credential vault is not enabled. Set WC_VAULT_ENABLED=true and "
                "configure WC_VAULT_CLIENT_ID / WC_VAULT_CLIENT_TOKEN."
            )
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            return await self._vault_login.run(session, credential_hint)

    async def search(self, req: SearchRequest) -> SearchResult:
        if self._search_tier is None:
            raise SearchNotConfiguredError()
        items = await self._search_tier.search(
            req.query,
            max_results=req.max_results,
            fetch_contents=req.fetch_contents,
        )
        return SearchResult(
            success=True,
            query=req.query,
            provider=self._search_tier.provider_name,
            results=items,
            timestamp=datetime.now(timezone.utc),
        )

    async def create_session(self, opts: SessionCreate) -> SessionInfo:
        session = await self._session_manager.create_session(
            opts, enable_tracing=opts.enable_tracing
        )
        return SessionInfo(
            id=session.id,
            name=session.name,
            created_at=session.created_at,
            last_active=session.last_active,
            ttl_seconds=session.ttl_seconds,
            current_url=None,
            is_alive=True,
        )

    def list_sessions(self) -> list[SessionInfo]:
        return self._session_manager.list_sessions()

    async def close_session(self, session_id: str) -> None:
        await self._session_manager.close_session(session_id)

    async def get_session_activity(self, session_id: str, limit: int = 50) -> list[dict]:
        session = self._session_manager.get_session(session_id)
        return session.activity.get_entries(limit)

    def get_session_stats(self, session_id: str) -> dict:
        session = self._session_manager.get_session(session_id)
        return session.activity.get_stats()

    async def export_trace(self, session_id: str, path: str) -> str:
        return await self._session_manager.export_trace(session_id, path)

    async def navigate(self, session_id: str, req: NavigateRequest) -> ActionResult:
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            return await self._escalator.navigate(session, req)

    async def get_page_content(self, session_id: str) -> PageContent:
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            return await self._executor.get_page_content(session)

    async def click(self, session_id: str, req: ClickRequest) -> ActionResult:
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            return await self._executor.click(session, req)

    async def fill(self, session_id: str, req: FillRequest) -> ActionResult:
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            return await self._executor.fill(session, req)

    async def select(self, session_id: str, req: SelectRequest) -> ActionResult:
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            return await self._executor.select(session, req)

    async def submit(self, session_id: str, req: SubmitRequest) -> ActionResult:
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            return await self._executor.submit(session, req)

    async def execute_js(self, session_id: str, req: ExecuteJsRequest) -> ActionResult:
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            return await self._executor.execute_js(session, req)

    async def extract(self, session_id: str, req: ExtractRequest) -> ExtractResult:
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            return await self._executor.extract(session, req)

    async def get_html(self, session_id: str) -> HtmlResult:
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            return await self._executor.get_html(session)

    async def get_accessibility_tree(self, session_id: str) -> AccessibilityResult:
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            return await self._executor.get_accessibility_tree(session)

    async def configure_network_capture(
        self, session_id: str, req: NetworkCaptureRequest
    ) -> NetworkCaptureStatus:
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            session.network.configure(
                enabled=req.enabled, url_filter=req.url_filter, json_only=req.json_only
            )
        return NetworkCaptureStatus(
            success=True,
            enabled=session.network.enabled,
            url_filter=session.network.url_filter,
            json_only=session.network.json_only,
        )

    async def get_network_capture(
        self, session_id: str, limit: int = 50, url_filter: str | None = None
    ) -> NetworkCaptureResult:
        session = self._session_manager.get_session(session_id)
        self._session_manager.touch_session(session)
        # Wait for in-flight body reads so the snapshot is complete; capture
        # happens on background tasks that may still be running after navigate.
        await session.network.drain()
        entries = session.network.get_entries(limit=limit, url_filter=url_filter)
        return NetworkCaptureResult(
            success=True,
            count=len(entries),
            responses=entries,
            timestamp=datetime.now(UTC),
        )

    async def clear_network_capture(self, session_id: str) -> None:
        session = self._session_manager.get_session(session_id)
        self._session_manager.touch_session(session)
        session.network.clear()

    async def screenshot(self, session_id: str) -> ScreenshotResult:
        session = self._session_manager.get_session(session_id)
        async with session.lock:
            self._session_manager.touch_session(session)
            return await self._executor.screenshot(session)

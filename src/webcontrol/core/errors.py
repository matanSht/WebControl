class WebControlError(Exception):
    pass


class SessionNotFoundError(WebControlError):
    def __init__(self, session_id: str):
        super().__init__(f"Session not found: {session_id}")
        self.session_id = session_id


class MaxSessionsError(WebControlError):
    def __init__(self, max_sessions: int):
        super().__init__(f"Maximum sessions reached: {max_sessions}")
        self.max_sessions = max_sessions


class ElementNotFoundError(WebControlError):
    def __init__(self, ref: str):
        super().__init__(
            f"Element ref '{ref}' not found. Page may have changed — call get_page_content() to refresh."
        )
        self.ref = ref


class NavigationError(WebControlError):
    pass


class BlockedError(WebControlError):
    """Raised when every browser tier was served an anti-bot block page.

    Signals the caller to switch to read-only information gathering via the
    `search` tool (Tier S), or to retry with `fallback_to_search=true`.
    """

    def __init__(self, url: str, reason: str, tiers_tried: list[str]):
        tried = ", ".join(tiers_tried)
        super().__init__(
            f"Blocked at {url} after trying tier(s) [{tried}]: {reason}. "
            "Use the 'search' tool for read-only info, or retry navigate with "
            "fallback_to_search=true."
        )
        self.url = url
        self.reason = reason
        self.tiers_tried = tiers_tried


class ActionError(WebControlError):
    pass


class SearchError(WebControlError):
    pass


class SearchNotConfiguredError(WebControlError):
    def __init__(self) -> None:
        super().__init__(
            "Search tier is not configured. Set WC_SEARCH_TIER_ENABLED=true and WC_SEARCH_API_KEY."
        )


class VaultError(WebControlError):
    """Something went wrong talking to VaultAgent. Never carries the client token."""


class VaultNotConfiguredError(VaultError):
    pass


class VaultDeniedError(VaultError):
    """The vault refused: locked, expired handle, wrong origin, or unapproved device."""


class VaultUnsafeSessionError(VaultError):
    """This browser session cannot be trusted with a secret.

    Raised when a session has called execute_js, which lets the agent install an input
    listener that copies whatever is typed into somewhere it can read back
    (`document.title`, a hidden field, the URL hash). No amount of redaction downstream
    can undo that, so the only safe answer is to refuse the login on this session.
    """

    def __init__(self) -> None:
        super().__init__(
            "This session has executed JavaScript, so it cannot be trusted to receive a "
            "credential — page scripts could capture it as it is typed. Create a fresh "
            "session and log in there."
        )


class VaultTaintedSessionError(VaultError):
    """A read that would expose a secret the vault typed into this page."""

    def __init__(self, action: str) -> None:
        super().__init__(
            f"'{action}' is not permitted on a session the vault has filled a credential "
            f"into: it would return the DOM, which contains the secret in plaintext. Use "
            f"get_page_content() instead — it redacts."
        )
        self.action = action

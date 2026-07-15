"""Execute a vault login: snapshot -> plan -> redeem -> fill -> submit, up to N rounds.

The plaintext password exists in this module, on one local variable, for the duration of a
single `locator.fill()` call. That is the narrowest window the design allows, and this file
is where the whole system's central promise is actually kept or broken. Two rules:

  1. **A redeemed secret goes straight into `fill()`.** It is never logged, never stored,
     never put in an exception message, and never returned.
  2. **Any failure aborts the whole login**, clears the fields already filled, and tells
     the vault to burn the plan. Half a login is worse than none: it leaves a username
     typed into a page that may not be the page we thought it was.
"""

import logging

from playwright.async_api import Locator

from webcontrol.config import Settings
from webcontrol.core.errors import VaultError, VaultUnsafeSessionError
from webcontrol.core.login_snapshot import build_snapshot, revalidate_field
from webcontrol.core.page_parser import PageParser, _field_key
from webcontrol.core.session_manager import BrowserSession
from webcontrol.core.vault_tier import VaultProvider
from webcontrol.models.vault import (
    ClickStep,
    FillStep,
    Plan,
    ResnapshotStep,
    SelectStep,
    VaultLoginOutcome,
    VaultLoginResult,
    WaitForStep,
)

logger = logging.getLogger("webcontrol.vault_login")

_WAIT_SELECTOR = {
    "password_field": "input[type=password]",
    "otp_field": "input[autocomplete=one-time-code], input[name*=otp i], input[name*=code i]",
}


class VaultLogin:
    def __init__(self, vault: VaultProvider, parser: PageParser, settings: Settings) -> None:
        self._vault = vault
        self._parser = parser
        self._settings = settings

    async def run(
        self, session: BrowserSession, credential_hint: str | None = None
    ) -> VaultLoginResult:
        # An agent that has run its own JavaScript in this page could have installed an
        # input listener that copies the password somewhere it can read it back. Redaction
        # downstream cannot undo that, so refuse before any secret exists.
        if session.js_executed:
            raise VaultUnsafeSessionError()

        filled = 0
        continuation: str | None = None

        for round_ in range(1, self._settings.vault_max_plan_rounds + 1):
            snapshot, locators = await build_snapshot(session.page)

            resp = await self._vault.plan(
                snapshot,
                session_id=session.id,
                credential_hint=credential_hint,
                continuation_of=continuation,
            )

            if resp.status != "ok" or resp.plan is None:
                return await self._non_plan_result(session, resp, filled)

            plan = resp.plan
            try:
                filled += await self._execute(session, plan, locators)
            except VaultError:
                await self._abort(session, plan, locators)
                raise
            except Exception as exc:
                await self._abort(session, plan, locators)
                logger.warning("vault login failed during execution: %s", type(exc).__name__)
                return VaultLoginResult(
                    outcome=VaultLoginOutcome.ABORTED,
                    reason=f"the login was abandoned partway through ({type(exc).__name__}); "
                    f"any fields already filled were cleared",
                    fields_filled=filled,
                    page_content=await self._parser.parse(session),
                )

            if not _ends_with_resnapshot(plan):
                await self._vault.report(plan_id=plan.plan_id, outcome="success")
                return await self._finish(session, filled)

            # The plan asked to see the next page (a username-first flow, or a consent
            # banner that has now been dismissed). Loop and re-plan against what is there.
            await self._vault.report(plan_id=plan.plan_id, outcome="success")
            continuation = plan.plan_id

        return VaultLoginResult(
            outcome=VaultLoginOutcome.FAILED,
            reason=f"the login did not complete within {self._settings.vault_max_plan_rounds} "
            f"rounds; it may need a step the vault cannot perform",
            fields_filled=filled,
            page_content=await self._parser.parse(session),
        )

    async def _execute(
        self, session: BrowserSession, plan: Plan, locators: dict[str, Locator]
    ) -> int:
        """Run one plan's steps. Returns how many secrets were filled."""
        # Validate the whole plan against our own snapshot before performing any of it.
        # A plan that references a field we did not report is either a bug or an attack;
        # either way we must not have half-executed it by the time we notice.
        for step in plan.steps:
            field_id = getattr(step, "field_id", None)
            if field_id is not None and field_id not in locators:
                raise VaultError(
                    f"the vault's plan references '{field_id}', which is not on this page"
                )

        filled = 0
        for step in plan.steps:
            if isinstance(step, FillStep):
                await self._fill_secret(session, plan, step, locators[step.field_id])
                filled += 1
            elif isinstance(step, ClickStep):
                await locators[step.field_id].click(timeout=self._settings.action_timeout_ms)
            elif isinstance(step, SelectStep):
                await locators[step.field_id].select_option(
                    step.value, timeout=self._settings.action_timeout_ms
                )
            elif isinstance(step, WaitForStep):
                await self._wait(session, step)
            elif isinstance(step, ResnapshotStep):
                break
        return filled

    async def _fill_secret(
        self, session: BrowserSession, plan: Plan, step: FillStep, locator: Locator
    ) -> None:
        """Redeem one handle and type it. The only place a plaintext secret exists."""
        # Re-check the element is still what the plan thought it was. If a "show password"
        # toggle flipped it to type=text, refuse: the secret would be left visible in the
        # DOM for every later screenshot and read.
        if not await revalidate_field(locator, step.expect_type):
            raise VaultError(
                f"'{step.field_id}' is no longer a {step.expect_type} field; the page changed "
                f"underneath the plan and the login was abandoned rather than risk typing a "
                f"secret into the wrong element"
            )

        # The vault re-checks this URL against the site the handle was minted for. Reading
        # it live, here, is what makes that check meaningful: if the agent navigated away
        # since the plan was built, this is a different origin and the redeem is refused.
        current_url = session.page.url

        # Redeemed and consumed on the next line. It is not logged, stored, or returned.
        # (No attempt is made to scrub it from memory afterwards: Python strings are
        # immutable and the interpreter copies freely, so that would be theatre. The real
        # mitigations are the vault's 60-second handle TTL and its origin check.)
        secret = await self._vault.redeem(
            plan_id=plan.plan_id,
            handle=step.source.handle,
            session_id=session.id,
            current_url=current_url,
        )
        await locator.fill(secret, timeout=self._settings.action_timeout_ms)

        # Mark the session and the field. From here on, reads that would return the DOM are
        # refused, and this field's value is withheld from every PageContent.
        session.vault_tainted = True
        name, field_id = await _identity_of(locator)
        session.tainted_keys.add(_field_key(name, field_id))

        session.activity.record(
            action="vault_fill", ref=step.field_id, duration_ms=0, success=True
        )

    async def _wait(self, session: BrowserSession, step: WaitForStep) -> None:
        if step.kind == "navigation":
            await session.page.wait_for_load_state(
                "domcontentloaded", timeout=step.timeout_ms
            )
            return
        selector = _WAIT_SELECTOR[step.kind]
        try:
            await session.page.wait_for_selector(
                selector, timeout=step.timeout_ms, state="visible"
            )
        except Exception:
            # Not fatal. The next round re-snapshots and will simply see whatever is there.
            logger.debug("wait_for %s timed out", step.kind)

    async def _abort(
        self, session: BrowserSession, plan: Plan, locators: dict[str, Locator]
    ) -> None:
        """Clear what we typed and burn the plan. Never leave a half-filled login behind."""
        for step in plan.steps:
            if isinstance(step, FillStep) and step.field_id in locators:
                try:
                    await locators[step.field_id].fill("", timeout=2000)
                except Exception:
                    logger.debug("could not clear %s during abort", step.field_id)
        await self._vault.report(plan_id=plan.plan_id, outcome="aborted")

    async def _finish(self, session: BrowserSession, filled: int) -> VaultLoginResult:
        """Work out whether the login actually worked, from the page we ended up on."""
        try:
            await session.page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:
            pass

        content = await self._parser.parse(session)
        still_has_password = any(f.field_type == "password" for f in content.forms)
        has_otp = any(
            f.autocomplete == "one-time-code" or "code" in (f.name or "").lower()
            for f in content.forms
        )

        if has_otp:
            outcome = VaultLoginOutcome.MFA_REQUIRED
            reason = "the site is asking for a second factor"
        elif still_has_password:
            outcome = VaultLoginOutcome.FAILED
            reason = "a password field is still present, so the credentials were probably rejected"
        else:
            outcome = VaultLoginOutcome.SUCCESS
            reason = ""

        return VaultLoginResult(
            outcome=outcome, reason=reason, fields_filled=filled, page_content=content
        )

    async def _non_plan_result(
        self, session: BrowserSession, resp, filled: int
    ) -> VaultLoginResult:
        outcome = {
            "approval_required": VaultLoginOutcome.PENDING_APPROVAL,
            "ambiguous": VaultLoginOutcome.AMBIGUOUS,
            "no_credential": VaultLoginOutcome.NO_CREDENTIAL,
            "not_a_login": VaultLoginOutcome.NOT_A_LOGIN,
            "no_plan": VaultLoginOutcome.FAILED,
        }[resp.status]
        return VaultLoginResult(
            outcome=outcome,
            reason=resp.reason,
            fields_filled=filled,
            approval=resp.approval,
            choices=resp.choices,
            page_content=await self._parser.parse(session),
        )


def _ends_with_resnapshot(plan: Plan) -> bool:
    return any(isinstance(s, ResnapshotStep) for s in plan.steps)


async def _identity_of(locator: Locator) -> tuple[str, str]:
    try:
        return await locator.evaluate(
            "e => [e.getAttribute('name') || '', e.id || '']"
        )
    except Exception:
        return "", ""

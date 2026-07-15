"""The WebControl side of the VaultAgent contract.

These mirror VaultAgent's own models. They are duplicated rather than shared because the
two services are deployed and versioned independently, and a shared package would couple
them; the contract is small enough that duplication is the cheaper cost.

The important asymmetry: what WebControl *sends* describes the page but contains no field
values, and what it *receives* describes actions but contains no secrets.
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from webcontrol.models.page import PageContent


class SnapshotField(BaseModel):
    field_id: str
    tag: str
    type: str = ""
    name: str = ""
    id_attr: str = ""
    autocomplete: str = ""
    aria_label: str = ""
    label: str = ""
    placeholder: str = ""
    required: bool = False
    visible: bool = True
    in_viewport: bool = False
    disabled: bool = False
    form_index: int | None = None
    # A bool, never the value. The page may already hold a secret; the vault has no need
    # to know what it is, only that the field is populated.
    has_value: bool = False
    nearby_text: str = ""
    css_path: str = ""


class SnapshotButton(BaseModel):
    field_id: str
    tag: str
    type: str = ""
    text: str = ""
    aria_label: str = ""
    form_index: int | None = None
    visible: bool = True
    in_viewport: bool = False
    disabled: bool = False
    css_path: str = ""


class LoginSnapshot(BaseModel):
    url: str
    title: str = ""
    text_excerpt: str = ""
    fields: list[SnapshotField] = []
    buttons: list[SnapshotButton] = []


class SecretHandle(BaseModel):
    handle: str
    kind: Literal["username", "password", "totp"]


class FillStep(BaseModel):
    op: Literal["fill"] = "fill"
    field_id: str
    source: SecretHandle
    expect_type: Literal["password", "email", "text", "tel"]


class ClickStep(BaseModel):
    op: Literal["click"] = "click"
    field_id: str
    expect_kind: Literal["submit", "consent", "next"]


class SelectStep(BaseModel):
    op: Literal["select"] = "select"
    field_id: str
    value: str


class WaitForStep(BaseModel):
    op: Literal["wait_for"] = "wait_for"
    kind: Literal["password_field", "otp_field", "navigation"]
    timeout_ms: int = 5000


class ResnapshotStep(BaseModel):
    op: Literal["resnapshot"] = "resnapshot"


Step = Annotated[
    FillStep | ClickStep | SelectStep | WaitForStep | ResnapshotStep,
    Field(discriminator="op"),
]


class Plan(BaseModel):
    plan_id: str
    origin: str
    page_kind: str
    steps: list[Step]
    expires_at: datetime
    strategy: str = "heuristic"
    confidence: float = 1.0
    round: int = 1


class CredentialChoice(BaseModel):
    credential_id: str
    label: str
    username_masked: str


class ApprovalRef(BaseModel):
    approval_id: str
    url: str
    reason: str
    expires_at: datetime


class PlanResponse(BaseModel):
    status: Literal[
        "ok", "approval_required", "ambiguous", "no_credential", "not_a_login", "no_plan"
    ]
    plan: Plan | None = None
    approval: ApprovalRef | None = None
    choices: list[CredentialChoice] = []
    reason: str = ""


class VaultLoginOutcome(StrEnum):
    SUCCESS = "success"
    MFA_REQUIRED = "mfa_required"
    FAILED = "failed"
    NO_CREDENTIAL = "no_credential"
    NOT_A_LOGIN = "not_a_login"
    AMBIGUOUS = "ambiguous"
    PENDING_APPROVAL = "pending_approval"
    APPROVAL_EXPIRED = "approval_expired"
    ORIGIN_CHANGED = "origin_changed"
    ABORTED = "aborted"
    UNSAFE_SESSION = "unsafe_session"


class VaultLoginRequest(BaseModel):
    # Deliberately NO url field. The vault picks the credential from the browser's live
    # URL. If the agent could name the site, it could name a site whose password it wanted.
    credential_hint: str | None = None


class VaultLoginResult(BaseModel):
    outcome: VaultLoginOutcome
    reason: str = ""
    fields_filled: int = 0
    # Present unless the session is unusable. Always redacted.
    page_content: PageContent | None = None
    approval: ApprovalRef | None = None
    choices: list[CredentialChoice] = []

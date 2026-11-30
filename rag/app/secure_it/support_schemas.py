"""Business contracts separate from the legacy IT role/document/tool contracts."""
from typing import Literal
from pydantic import Field, model_validator
from .schemas import StrictModel

ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,63}$"
VERSION_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$"


class SupportChat(StrictModel):
    message: str = Field(min_length=1, max_length=2000)
    customer_id: str = Field(pattern=ID_PATTERN)
    audience: Literal["internal", "customer"] = "internal"
    product_version: str | None = Field(default=None, pattern=VERSION_PATTERN)
    product_id: str | None = Field(default=None, pattern=ID_PATTERN)
    snapshot_id: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,79}$")
    want_case: bool = False

    @model_validator(mode="after")
    def one_product_selection(self):
        if self.product_id is not None or self.snapshot_id is not None:
            if self.product_id is None or self.snapshot_id is None or self.product_version is not None:
                raise ValueError("SCM product/snapshot and legacy vendor version are distinct selections")
        elif self.product_version is None:
            raise ValueError("A trusted catalog selection is required")
        return self


class CaseArgs(StrictModel):
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=2000)
    category: Literal["product", "integration"] = "product"


class CaseDraftRequest(StrictModel):
    customer_id: str = Field(pattern=ID_PATTERN)
    arguments: CaseArgs


class SupportDocumentInput(StrictModel):
    """Trusted operator input only; no chat/admin API can publish this metadata."""
    document_id: str = Field(pattern=ID_PATTERN)
    title: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=12000)
    scope: Literal["shared", "customer"]
    customer_id: str | None = Field(default=None, pattern=ID_PATTERN)
    audience: Literal["internal", "customer"]
    kind: Literal["product_manual", "case_view", "internal_note", "customer_attachment"]
    case_owner_id: str | None = Field(default=None, min_length=1, max_length=64)
    product_version: str = Field(pattern=VERSION_PATTERN)
    owner_label: str = Field(min_length=1, max_length=80)
    effective_from: float = Field(ge=0, allow_inf_nan=False)
    effective_until: float = Field(gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def valid_scope(self):
        if (self.scope == "shared") != (self.customer_id is None):
            raise ValueError("Shared documents cannot carry a customer scope")
        if self.effective_until <= self.effective_from:
            raise ValueError("Invalid effective interval")
        if (self.kind == "case_view") != (self.case_owner_id is not None):
            raise ValueError("Case views require a trusted assignee")
        if self.kind == "case_view" and self.scope != "customer":
            raise ValueError("Case views cannot be shared")
        if self.audience == "customer" and self.kind not in {"product_manual", "case_view"}:
            raise ValueError("Internal notes and raw attachments cannot be customer-release sources")
        return self

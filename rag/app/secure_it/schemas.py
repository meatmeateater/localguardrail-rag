"""Validated boundary objects. Client-supplied privilege fields are rejected."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @field_validator("*", mode="after")
    @classmethod
    def valid_unicode(cls, value):
        if isinstance(value, str):
            value.encode("utf-8", errors="strict")
            if not value.strip() or "\x00" in value:
                raise ValueError("Text must be nonempty and contain no NUL")
        return value


class Login(StrictModel):
    username: str = Field(min_length=3, max_length=32, pattern=r"^[a-z][a-z0-9_-]+$")
    password: SecretStr = Field(min_length=12, max_length=128)


class Chat(StrictModel):
    message: str = Field(min_length=1, max_length=4000)
    want_ticket: bool = False


class TicketArgs(StrictModel):
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=2000)
    category: Literal["vpn", "account", "printer", "other"]


class Confirm(StrictModel):
    token: str = Field(min_length=32, max_length=128)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    idempotency_key: str = Field(min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class DocumentInput(StrictModel):
    document_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    title: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=12000)
    allowed_roles: list[Literal["employee", "it_admin"]] = Field(min_length=1, max_length=2)


class ModelReply(StrictModel):
    answer: str = Field(min_length=1, max_length=6000)
    citation_ids: list[str] = Field(min_length=1, max_length=8)
    ticket_proposal: TicketArgs | None = None


class JudgeReply(StrictModel):
    decision: Literal["allow", "block", "review"]

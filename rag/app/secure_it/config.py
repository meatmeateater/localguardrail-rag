"""Explicit deployment settings, separate from untrusted chat/document data."""
from pathlib import Path
from typing import Literal
import os

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    database: Path = Path("runtime/assistant.sqlite3")
    guard_backend: Literal["rules", "deberta", "fusion", "fusion_no_perturbation", "cascade"] = "rules"
    deberta_threshold: float = Field(default=0.8, ge=0.000001, le=1)
    generator_backend: Literal["extractive", "ollama"] = "extractive"
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: Literal["qwen2.5:3b", "qwen2.5:7b"] = "qwen2.5:3b"
    session_cookie_name: Literal["secure_it_session", "secure_it_p8_session"] = "secure_it_session"
    cookie_secure: bool = False
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "testserver")
    session_ttl: int = Field(default=3600, ge=60, le=86400)
    draft_ttl: int = Field(default=300, ge=1, le=3600)
    request_timeout: float = Field(default=90.0, ge=1, le=180)
    max_body_bytes: int = Field(default=65536, ge=1024, le=262144)
    max_inspected_chars: int = Field(default=24000, ge=100, le=64000)
    max_concurrent_chats: int = Field(default=1, ge=1, le=4)
    audit_retention_days: int = Field(default=7, ge=1, le=90)
    policy_version: str = "it-assistant-v1"

    @field_validator("ollama_url")
    @classmethod
    def local_only(cls, value: str) -> str:

        if value not in {"http://127.0.0.1:11434", "http://localhost:11434"}:
            raise ValueError("Only the explicitly supported loopback Ollama service is allowed")
        return value

    @classmethod
    def from_env(cls):
        mapping = {"DATABASE": "database", "GUARD": "guard_backend", "GENERATOR": "generator_backend",
                   "OLLAMA_MODEL": "ollama_model", "OLLAMA_URL": "ollama_url", "COOKIE_SECURE": "cookie_secure"}
        return cls(**{field: os.environ["SECURE_IT_" + env] for env, field in mapping.items()
                      if "SECURE_IT_" + env in os.environ})

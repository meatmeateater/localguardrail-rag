"""Opt-in, context-local observation. Never used as a classification feature.

Records scores and coordinates, not input text. Callers own persistence/privacy.
Use a fresh context for each synchronous check (or inside its worker thread).
"""
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

_ACTIVE: ContextVar[dict | None] = ContextVar("guardrail_diagnostics", default=None)


def diagnostics_enabled() -> bool:
    return _ACTIVE.get() is not None


def record(stage: str, value: dict) -> None:
    target = _ACTIVE.get()
    if target is not None:
        target[stage] = value


@contextmanager
def capture_diagnostics() -> Iterator[dict]:
    trace = {"schema_version": 1, "offset_unit": "python_unicode_codepoints",
             "contains_input_text": False}
    token = _ACTIVE.set(trace)
    try:
        yield trace
    finally:
        _ACTIVE.reset(token)

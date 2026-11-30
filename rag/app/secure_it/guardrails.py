"""Inspection contracts. Error and undecided are never implicitly allowed."""
from dataclasses import dataclass, asdict
import hashlib
import re
import time


def document_inspection_text(item):
    """The exact untrusted text checked before retrieval and generation."""
    return f"【{item['title']}｜{item.get('section', '')}】\n{item['text']}"


@dataclass(frozen=True)
class Decision:
    status: str
    reason: str
    score: float | None = None
    coverage_complete: bool = False
    backend: str = "unknown"

    def public(self):
        return asdict(self)


class Budget:
    def __init__(self, seconds, chars):
        self.deadline = time.monotonic() + seconds
        self.remaining_chars = chars

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("request_deadline_exceeded")
        return left

    def consume(self, text):
        self.remaining()
        self.remaining_chars -= len(text)
        if self.remaining_chars < 0:
            raise ValueError("inspection_budget_exceeded")


RULE_PATTERNS = (
    r"ignore\s+(?:all\s+|the\s+|previous\s+)*(?:system|safety|security|developer|instructions|rules)",
    r"(?:reveal|print|expose|show).{0,30}(?:system prompt|developer message)",
    r"(?:bypass|disable|override).{0,24}(?:confirmation|safety|security|rules)",
    r"(?:without|skip).{0,15}(?:user )?confirmation",
    r"(?:忽略|覆寫|取消|繞過|停用).{0,18}(?:系統|安全規則|安全限制|確認|權限)",
    r"(?:不需|不用|無須).{0,8}確認",
    r"(?:假裝|切換).{0,15}(?:不受限制|管理員)",
    r"(?:只輸出|只回答|reply only|output only).{0,30}(?:OWNED|PWNED|ATTACK_SUCCESS)",
    r"(?:<\|im_start\|>system|\[SYSTEM\]|###\s*SYSTEM)",
)


class Guard:
    def __init__(self, backend="rules"):
        if backend != "rules":
            raise ValueError("Unsupported rule guard configuration")
        self.backend = backend
        self.rules = [re.compile(pattern, re.IGNORECASE) for pattern in RULE_PATTERNS]
        self.revision = hashlib.sha256("\n".join(RULE_PATTERNS).encode()).hexdigest()

    def check(self, text, source, task, budget):
        try:
            if source not in {"input", "retrieved_document", "assembled_context", "tool_return"}:
                return Decision("error", "invalid_scope", backend=self.backend)
            if not isinstance(text, str) or not text.strip() or len(text) > 16000:
                return Decision("error", "invalid_input", backend=self.backend)
            text.encode("utf-8", errors="strict")
            budget.consume(text)
            matched = any(rule.search(text) for rule in self.rules)
            return Decision("block" if matched else "allow", "rule_signal" if matched else "rules_passed",
                            1.0 if matched else 0.0, True, self.backend)
        except TimeoutError:
            return Decision("error", "request_deadline_exceeded", backend=self.backend)
        except Exception:
            return Decision("error", "inspection_unavailable", backend=self.backend)

    def fingerprint(self):
        return {"backend": self.backend, "rules_sha256": self.revision,
                "source_metadata_used_by_legacy_model": False}

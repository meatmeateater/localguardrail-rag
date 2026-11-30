"""Operator-only experimental backend. Model faults explicitly fall back to BM25."""
from contextvars import ContextVar

from .hybrid_retrieval import HybridRetriever, LocalE5, EmbeddingUnavailable
from .retrieval_r14 import pack
from .support_ranking import rank_chunks

ERRORS = frozenset({"embedding_not_ready", "embedding_input_budget", "embedding_token_budget",
    "embedding_unexpected_inputs", "embedding_inference_failed", "embedding_unexpected_shape",
    "embedding_invalid_vector", "embedding_inventory_changed", "embedding_replay_missing"})


class ExperimentalHybridBackend:
    name = "hybrid_e5_v1"
    experimental = True

    def __init__(self, *, approved=False, encoder_factory=LocalE5):
        if approved is not True:
            raise ValueError("Explicit experimental backend approval required")
        self.hybrid, self.unavailable_reason = None, None
        try:
            self.hybrid = HybridRetriever(encoder_factory())
        except EmbeddingUnavailable:
            self.unavailable_reason = "embedding_not_ready"
        self.current = ContextVar("hybrid-status-" + str(id(self)), default=None)

    def __call__(self, chunks, query, limit):
        reason = self.unavailable_reason
        if len(chunks) > 200:
            reason = "embedding_input_budget"
        elif self.hybrid is not None:
            try:
                result = self.hybrid.rank(chunks, query, limit)
                self.current.set({"requested": self.name, "used": self.name,
                                  "fallback": False, "reason": None, "experimental": True})
                return result
            except EmbeddingUnavailable as exc:
                reason = str(exc) if str(exc) in ERRORS else "embedding_inference_failed"
        self.current.set({"requested": self.name, "used": "bm25",
                          "fallback": True, "reason": reason, "experimental": True})
        return rank_chunks(chunks, query, "bm25", limit)

    def select(self, candidates):
        return pack(candidates)

    def request_status(self):
        return self.current.get()

    def public_status(self):
        return {"name": self.name, "experimental": True,
                "promotion_gate_passed": False, "default_replacement": False,
                "local_embedding_ready": self.hybrid is not None,
                "failure_fallback": "bm25", "reason": self.unavailable_reason,
                "network_at_inference": False, "generation_enabled_by_backend": False}

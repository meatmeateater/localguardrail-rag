"""Operator-selected Hybrid mainline; historical experiments remain unchanged."""
from .anchored_hybrid import AnchorParameters
from .hybrid_retrieval import LocalE5
from .independent_backend import AnchoredHybridBackend


class MainHybridBackend(AnchoredHybridBackend):
    experimental = False

    def __init__(self, *, encoder_factory=LocalE5):


        super().__init__(approved=True, parameters=AnchorParameters(1, .25),
                         encoder_factory=encoder_factory)

    def __call__(self, chunks, query, limit):
        result = super().__call__(chunks, query, limit)
        self.current.set({**self.current.get(), "experimental": False})
        return result

    def public_status(self):
        return {**super().public_status(), "experimental": False,
                "default_replacement": True, "adoption": "operator_selected_mainline",
                "promotion_gate_passed": False, "historical_r29_zero_regression_gate_passed": False,
                "max_embedding_candidates": 200, "scalability_validated": False}


def build_retrieval(name, *, encoder_factory=LocalE5):
    if name == "hybrid":
        return MainHybridBackend(encoder_factory=encoder_factory)
    if name == "bm25":
        return None
    raise ValueError("Unknown retrieval mode")

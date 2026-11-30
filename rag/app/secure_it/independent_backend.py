"""Explicit laboratory adapters for independent recall and the anchor repair."""
from .anchored_hybrid import AnchoredHybridRetriever, AnchorParameters, METHOD as ANCHOR_METHOD
from .hybrid_retrieval import LocalE5
from .independent_hybrid import IndependentHybridRetriever, HybridParameters, METHOD
from .retrieval_backend import ExperimentalHybridBackend


class IndependentHybridBackend(ExperimentalHybridBackend):
    name = METHOD

    def __init__(self, *, approved=False, parameters=HybridParameters(1, .85), encoder_factory=LocalE5):
        self.parameters = parameters
        super().__init__(approved=approved, encoder_factory=encoder_factory)
        if self.hybrid is not None:
            self.hybrid = IndependentHybridRetriever(self.hybrid.encoder, parameters)

    def public_status(self):
        return {**super().public_status(), "independent_dense": True, "lexical_anchors": False,
                "parameters": vars(self.parameters), "relevance_floor_is_not_semantic_certification": True}


class AnchoredHybridBackend(ExperimentalHybridBackend):
    name = ANCHOR_METHOD

    def __init__(self, *, approved=False, parameters=AnchorParameters(), encoder_factory=LocalE5):
        self.parameters = parameters
        super().__init__(approved=approved, encoder_factory=encoder_factory)
        if self.hybrid is not None:
            self.hybrid = AnchoredHybridRetriever(self.hybrid.encoder, parameters)

    def public_status(self):
        return {**super().public_status(), "independent_dense": True, "lexical_anchors": True,
                "parameters": vars(self.parameters), "relevance_floor_is_not_semantic_certification": True}

"""Protect one high-body-overlap lexical anchor per clause, then fill using RRF."""
from dataclasses import dataclass
import math

from .independent_hybrid import IndependentHybridRetriever, HybridParameters
from .retrieval_r14 import IDENTIFIER, pack, query_parts
from .support_ranking import tokens
from .weighted_retrieval import rank as lexical_rank, Parameters

METHOD = "independent_e5_anchors_v3"


@dataclass(frozen=True)
class AnchorParameters:
    metadata_weight: float = 1.0
    min_body_coverage: float = .5

    def __post_init__(self):
        for value in (self.metadata_weight, self.min_body_coverage):
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError("Invalid lexical anchor parameters")
        if self.min_body_coverage == 0:
            raise ValueError("Nonzero body coverage required")

    @property
    def name(self):
        return f"w{self.metadata_weight:g}-coverage{self.min_body_coverage:g}"


GRID = tuple(AnchorParameters(w, c) for w in (0, .25, 1) for c in (.25, .5))


class AnchoredHybridRetriever:
    name = METHOD

    def __init__(self, encoder, parameters=AnchorParameters()):
        self.parameters = parameters
        self.independent = IndependentHybridRetriever(encoder, HybridParameters(1, .85))
        self.encoder = encoder

    def rank(self, chunks, question, limit=200):
        parts, chunks = query_parts(question), list(chunks)

        fused = self.independent.rank(chunks, question, limit)
        identifiers = {v.lower() for v in IDENTIFIER.findall(question)}
        allowed = {c["id"] for c in chunks if all(v in
            (c["title"] + " " + c.get("section", "") + " " + c["text"]).lower() for v in identifiers)}
        anchors, seen = [], set()
        for part in parts:
            terms = set(tokens(part))
            if not terms:
                continue
            ordered = lexical_rank(chunks, part, Parameters(self.parameters.metadata_weight))
            for c in ordered:
                if c["id"] not in allowed:
                    continue
                ratio = len(terms.intersection(tokens(c["text"]))) / len(terms)
                if ratio >= self.parameters.min_body_coverage:
                    if c["id"] not in seen:
                        anchors.append({**c, "retrieval_method": METHOD, "lexical_anchor": True,
                                        "anchor_body_coverage": ratio})
                        seen.add(c["id"])
                    break
        result = list(anchors)
        for c in fused:
            if c["id"] not in seen:
                result.append({**c, "retrieval_method": METHOD, "lexical_anchor": False})
                seen.add(c["id"])
        return result[:limit]

    def retrieve(self, chunks, question):
        return pack(self.rank(chunks, question))

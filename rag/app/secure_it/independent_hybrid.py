"""Independent dense recall on caller-authorized candidates, with tunable abstention."""
from dataclasses import dataclass
import math

from .hybrid_retrieval import BRANCH_K, RRF_K, EmbeddingUnavailable, check_vector, passage
from .retrieval_r14 import IDENTIFIER, pack, query_parts
from .support_ranking import rank_chunks

METHOD = "independent_e5_rrf_v2"


@dataclass(frozen=True)
class HybridParameters:
    dense_weight: float = 1.0
    min_similarity: float = 0.0

    def __post_init__(self):
        if (type(self.dense_weight) not in (int, float) or not math.isfinite(self.dense_weight)
                or not 0 < self.dense_weight <= 4 or type(self.min_similarity) not in (int, float)
                or not math.isfinite(self.min_similarity) or not 0 <= self.min_similarity <= 1):
            raise ValueError("Invalid independent hybrid parameters")

    @property
    def name(self):
        return f"d{self.dense_weight:g}-floor{self.min_similarity:g}"


GRID = tuple(HybridParameters(w, floor) for w in (.5, 1, 2) for floor in (0, .75, .80, .85, .90))


class IndependentHybridRetriever:
    name = METHOD

    def __init__(self, encoder, parameters=HybridParameters()):
        self.encoder, self.parameters = encoder, parameters

    def rank(self, chunks, question, limit=200):
        parts, chunks = query_parts(question), list(chunks)
        if (type(limit) is not int or not 1 <= limit <= 200 or len(chunks) > 200
                or len({c["id"] for c in chunks}) != len(chunks)):
            raise ValueError("Invalid authorized hybrid inventory")
        identifiers = {v.lower() for v in IDENTIFIER.findall(question)}
        pool = sorted((c for c in chunks if all(v in
            (c["title"] + " " + c.get("section", "") + " " + c["text"]).lower()
            for v in identifiers)), key=lambda c: c["id"])
        if not pool:
            return []


        vectors = self.encoder.encode([passage(c) for c in pool])
        if len(vectors) != len(pool):
            raise EmbeddingUnavailable("embedding_inventory_changed")
        vectors = [check_vector(v) for v in vectors]
        allowed, queues = {c["id"] for c in pool}, []
        for part in parts:
            queries = self.encoder.encode(["query: " + part])
            if len(queries) != 1:
                raise EmbeddingUnavailable("embedding_inventory_changed")
            q = check_vector(queries[0])
            similarities = {c["id"]: sum(a * b for a, b in zip(q, v)) for c, v in zip(pool, vectors)}
            if max(similarities.values()) < self.parameters.min_similarity:
                queues.append([])
                continue
            lexical_all = [c for c in rank_chunks(chunks, part, "bm25", len(chunks)) if c["id"] in allowed]
            lexical_full_positions = {c["id"]: i for i, c in enumerate(lexical_all, 1)}
            lexical = lexical_all[:BRANCH_K]
            dense = sorted((c for c in pool if similarities[c["id"]] >= self.parameters.min_similarity),
                           key=lambda c: (-similarities[c["id"]], c["id"]))[:BRANCH_K]
            positions = [{c["id"]: i for i, c in enumerate(order, 1)} for order in (lexical, dense)]
            by_id = {c["id"]: c for c in [*lexical, *dense]}
            scores = {cid: (1 / (RRF_K + positions[0][cid]) if cid in positions[0] else 0) +
                (self.parameters.dense_weight / (RRF_K + positions[1][cid]) if cid in positions[1] else 0)
                for cid in by_id}
            queues.append([{**by_id[cid], "relevance": scores[cid], "retrieval_method": METHOD,
                "dense_similarity": similarities[cid], "lexical_rank": lexical_full_positions.get(cid),
                "lexical_in_rrf": cid in positions[0],
                "dense_rank": positions[1].get(cid)}
                for cid in sorted(scores, key=lambda cid: (-scores[cid], cid))])
        merged, seen = [], set()
        for i in range(max(map(len, queues), default=0)):
            for queue in queues:
                if i < len(queue) and queue[i]["id"] not in seen:
                    merged.append(queue[i])
                    seen.add(queue[i]["id"])
        return merged[:limit]

    def retrieve(self, chunks, question):
        return pack(self.rank(chunks, question))

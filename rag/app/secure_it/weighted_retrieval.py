"""Field-weighted BM25 with explicit-clause scheduling. No task labels or storage."""
from collections import Counter
from dataclasses import dataclass
import math

from .retrieval_r14 import IDENTIFIER, pack, payload_bytes, query_parts
from .support_ranking import tokens


@dataclass(frozen=True)
class Parameters:
    metadata_weight: float = 1.0
    b: float = .75
    split: bool = False

    def __post_init__(self):
        if (type(self.metadata_weight) not in (int, float) or not math.isfinite(self.metadata_weight)
                or not 0 <= self.metadata_weight <= 1 or type(self.b) not in (int, float)
                or not math.isfinite(self.b) or not 0 <= self.b <= 1 or type(self.split) is not bool):
            raise ValueError("Invalid weighted retrieval parameters")

    @property
    def name(self):
        return f"w{self.metadata_weight:g}-b{self.b:g}-split{int(self.split)}"


GRID = tuple(Parameters(w, b, split) for w in (0, .125, .25, .5, 1)
             for b in (.25, .75) for split in (False, True))
BASELINE = Parameters()


def rank(chunks, question, parameters=BASELINE):
    chunks = list(chunks)
    parts = query_parts(question) if parameters.split else [question]

    query_parts(question)
    if len(chunks) > 200 or len({c["id"] for c in chunks}) != len(chunks):
        raise ValueError("Invalid authorized candidate inventory")
    identifiers = {v.lower() for v in IDENTIFIER.findall(question)}
    eligible = {c["id"] for c in chunks if all(v in
        (c["title"] + " " + c.get("section", "") + " " + c["text"]).lower() for v in identifiers)}
    bags = []
    for c in chunks:
        body = Counter(tokens(c["text"].lower()))
        metadata = Counter(tokens((c["title"] + " " + c.get("section", "")).lower()))
        bag = {t: body[t] + parameters.metadata_weight * metadata[t] for t in body.keys() | metadata.keys()}
        bags.append({t: v for t, v in bag.items() if v > 0})
    df = Counter(t for bag in bags for t in bag)
    average = sum(sum(b.values()) for b in bags) / max(len(bags), 1)
    queues = []
    for part in parts:
        terms, scored = set(tokens(part)), []
        for c, bag in zip(chunks, bags):
            if c["id"] not in eligible:
                continue
            length = sum(bag.values())
            score = sum(math.log(1 + (len(bags) - df[t] + .5) / (df[t] + .5)) *
                (bag[t] * 2.2) / (bag[t] + 1.2 * (1 - parameters.b + parameters.b * length / max(average, 1)))
                for t in terms if t in bag)
            if score > 0:
                scored.append({**c, "relevance": score, "retrieval_method": parameters.name})
        queues.append(sorted(scored, key=lambda c: (-c["relevance"], c["id"])))
    result, seen = [], set()
    for i in range(max(map(len, queues), default=0)):
        for queue in queues:
            if i < len(queue) and queue[i]["id"] not in seen:
                result.append(queue[i])
                seen.add(queue[i]["id"])
    return result


def retrieve(chunks, question, parameters=BASELINE):
    selected = pack(rank(chunks, question, parameters))
    return {"chunks": selected, "evidence_payload_bytes": payload_bytes(selected), "method": parameters.name}

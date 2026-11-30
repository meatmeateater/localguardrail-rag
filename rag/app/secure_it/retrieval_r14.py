"""Offline retrieval candidate. No LLM, labels, persistence, or authority lookup."""
import json
import re

from .support_ranking import rank_chunks

METHODS = ("bm25", "split_balanced_v1")
TOP_K = 4
MAX_BYTES = 6000
MAX_PARTS = 4
IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_-]*\d[A-Za-z0-9_-]*")
SEPARATOR = re.compile(r"[；;。！？?\n]+|(?:，|,)?\s*(?:以及|另外|還有|並請)")


def query_parts(question):
    """Only explicit boundaries; never split '和/與' in lists of entities."""
    if not isinstance(question, str) or not question.strip() or len(question) > 500:
        raise ValueError("Expected a nonempty question of at most 500 characters")
    parts = []
    for raw in SEPARATOR.split(question):
        part = raw.strip(" \t\r\n，,：:")
        if len(part) >= 2 and part not in parts:
            parts.append(part)

    return parts if 2 <= len(parts) <= MAX_PARTS else [question]


def evidence_payload(chunks):
    """Only evidence bytes, not total prompt/schema/system or token count."""
    return {"evidence": [{"evidence_id": f"E{i}", "text": c["text"]}
                         for i, c in enumerate(chunks, 1)]}


def payload_bytes(chunks):
    return len(json.dumps(evidence_payload(chunks), ensure_ascii=False).encode("utf-8"))


def pack(chunks, *, limit=TOP_K, max_bytes=MAX_BYTES):
    if type(limit) is not int or not 1 <= limit <= TOP_K:
        raise ValueError("Limit must be 1-4")
    if type(max_bytes) is not int or not payload_bytes([]) <= max_bytes <= MAX_BYTES:
        raise ValueError("Invalid evidence byte ceiling")
    selected, seen = [], set()
    for chunk in chunks:
        if chunk["id"] in seen:
            continue
        seen.add(chunk["id"])
        if payload_bytes([*selected, chunk]) > max_bytes:
            continue
        selected.append(chunk)
        if len(selected) == limit:
            break
    return selected


def retrieve(chunks, question, method="bm25", *, limit=TOP_K, max_bytes=MAX_BYTES):
    """Caller supplies ONLY authorized candidates; this function cannot grant access."""
    if method not in METHODS:
        raise ValueError("Unknown R14 method")
    parts = query_parts(question)
    chunks = list(chunks)
    if len({c["id"] for c in chunks}) != len(chunks):
        raise ValueError("Duplicate candidate identity")

    identifiers = {v.lower() for v in IDENTIFIER.findall(question)}
    eligible_ids = {c["id"] for c in chunks if all(v in
        (c["title"] + " " + c.get("section", "") + " " + c["text"]).lower()
        for v in identifiers)}


    full = rank_chunks(chunks, question, "bm25", len(chunks))
    if method == "bm25" or len(parts) == 1:
        ranked = full
    else:
        queues = [[c for c in rank_chunks(chunks, part, "bm25", len(chunks))
                   if c["id"] in eligible_ids] for part in parts]
        ranked = [queue[i] for i in range(max(map(len, queues), default=0))
                  for queue in queues if i < len(queue)]
    selected = pack(ranked, limit=limit, max_bytes=max_bytes)
    return {"chunks": selected, "query_parts": parts if method != "bm25" else [question],
            "evidence_payload_bytes": payload_bytes(selected),
            "ranked_positive_count": len({c["id"] for c in ranked}),
            "method": method}


def coverage(chunks, groups):
    if not groups or any(not g for g in groups):
        raise ValueError("Empty labels must not become a vacuous retrieval success")
    found = {c["chunk_id"] for c in chunks}
    hits = [bool(found.intersection(g)) for g in groups]
    labelled = {v for group in groups for v in group}
    return {"all_groups_found": all(hits), "groups_found": sum(hits),
            "groups_required": len(groups),
            "labelled_chunk_fraction": len(found.intersection(labelled)) / len(found) if found else None}


def full_rank_diagnosis(chunks, question, groups):
    ranked = rank_chunks(chunks, question, "bm25", len(chunks))
    positions = {c["chunk_id"]: i for i, c in enumerate(ranked, 1)}
    return {"positive_chunks": len(ranked), "required_group_best_ranks":
            [min((positions[v] for v in g if v in positions), default=None) for g in groups],
            "interpretation": "rank_before_shared_byte_packing_NOT_answer_accuracy"}

"""Three deterministic text baselines. Statistics use only authorized candidates."""
from collections import Counter
import math
import re

STOP = frozenset({"如何", "什麼", "是否", "可以", "請問", "說明", "問題", "需要", "為何", "怎麼", "請依", "文件", "官方"})
DEFAULT_RANKER = "legacy_keyword"


def tokens(text):
    terms = []
    for word in re.findall(r"[a-z0-9_-]{2,}|[\u3400-\u9fff]+", text.lower()):
        if re.fullmatch(r"[\u3400-\u9fff]+", word):
            terms.extend(word[i:i+2] for i in range(len(word)-1) if word[i:i+2] not in STOP)
        else:
            terms.append(word)
    return terms


def rank_chunks(chunks, query, method="bm25", limit=4):
    if method not in {"legacy_keyword", "char_bigram", "bm25"}:
        raise ValueError("Unknown retrieval method")
    identifiers = {v.lower() for v in re.findall(r"[A-Za-z][A-Za-z0-9_-]*\d[A-Za-z0-9_-]*", query)}
    texts = [(c["title"] + " " + c.get("section", "") + " " + c["text"]).lower() for c in chunks]
    bags = [Counter(tokens(t)) for t in texts]
    query_terms = set(tokens(query))
    df = Counter(term for bag in bags for term in bag)
    average = sum(sum(b.values()) for b in bags) / max(len(bags), 1)
    legacy = set(re.findall(r"[a-z0-9]{2,}|[\u3400-\u9fff]{2,}", query.lower()))
    legacy |= {word[i:i+2] for word in list(legacy) if re.fullmatch(r"[\u3400-\u9fff]+", word) for i in range(len(word)-1)}
    from .support_documents import GENERIC_TERMS
    legacy = sorted(legacy - GENERIC_TERMS, key=lambda t: (-len(t), t))[:32]
    scored = []
    for chunk, text, bag in zip(chunks, texts, bags):
        anchor_text = (chunk["title"] + " " + chunk["text"]).lower() if method == "legacy_keyword" else text
        if identifiers and not all(identifier in anchor_text for identifier in identifiers):
            continue
        if method == "legacy_keyword":
            score = sum(min((chunk["title"] + " " + chunk["text"]).lower().count(t), 3) for t in legacy)
        elif method == "char_bigram":
            score = sum(min(bag[t], 3) for t in query_terms)
        else:
            length = sum(bag.values())
            score = sum(math.log(1 + (len(bags) - df[t] + .5) / (df[t] + .5)) *
                        (bag[t] * 2.2) / (bag[t] + 1.2 * (.25 + .75 * length / max(average, 1)))
                        for t in query_terms if bag[t])
        if score > 0:
            scored.append({**chunk, "relevance": score, "retrieval_method": method})
    return sorted(scored, key=lambda c: (-c["relevance"], c["id"]))[:limit]

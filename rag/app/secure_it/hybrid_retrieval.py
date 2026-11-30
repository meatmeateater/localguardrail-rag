"""Small local embedding + lexical RRF; receives authorized candidates only."""
from collections import OrderedDict
import hashlib
import math
import threading

from .embedding_assets import DEFAULT_DIRECTORY, verify_assets, REVISION
from .retrieval_r14 import query_parts, IDENTIFIER, pack
from .support_ranking import rank_chunks

METHOD = "hybrid_e5_v1"
RRF_K = 60
BRANCH_K = 40
DIMENSION = 384


class EmbeddingUnavailable(ValueError):
    pass


def text_key(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def passage(chunk):
    return "passage: " + chunk["title"] + "\n" + chunk.get("section", "") + "\n" + chunk["text"]


def check_vector(vector):
    if (not isinstance(vector, (list, tuple)) or len(vector) != DIMENSION
            or any(isinstance(v, bool) or not isinstance(v, (int, float))
                   or not math.isfinite(float(v)) for v in vector)
            or abs(sum(float(v) ** 2 for v in vector) - 1) > .001):
        raise EmbeddingUnavailable("embedding_invalid_vector")
    return [float(v) for v in vector]


class LocalE5:
    """No download/network; one bounded in-memory content-addressed LRU."""
    def __init__(self, directory=DEFAULT_DIRECTORY):
        try:
            directory = verify_assets(directory)
            import numpy as np
            import onnxruntime as ort
            from tokenizers import Tokenizer
            options = ort.SessionOptions()
            options.intra_op_num_threads = 2
            options.inter_op_num_threads = 1
            self.session = ort.InferenceSession(str(directory / "onnx/model_quantized.onnx"),
                sess_options=options, providers=["CPUExecutionProvider"])
            self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
            self.tokenizer.enable_padding(pad_id=self.tokenizer.token_to_id("<pad>"), pad_token="<pad>")
            self.np = np
        except Exception as exc:
            raise EmbeddingUnavailable("embedding_not_ready") from exc
        self.lock = threading.Lock()
        self.cache = OrderedDict()
        self.observed = {}
        self.record_vectors = False
        self.inference_batches = 0

    def encode(self, texts):
        if not isinstance(texts, list) or len(texts) > 200 or any(
                not isinstance(t, str) or not t or len(t) > 8000 for t in texts):
            raise EmbeddingUnavailable("embedding_input_budget")
        with self.lock:
            result = []
            for start in range(0, len(texts), 8):
                batch = texts[start:start + 8]
                missing = list(dict.fromkeys(t for t in batch if text_key(t) not in self.cache))
                if missing:
                    encoded = self.tokenizer.encode_batch(missing)
                    if any(len(e.ids) > 512 for e in encoded):
                        raise EmbeddingUnavailable("embedding_token_budget")
                    np = self.np
                    feed = {"input_ids": np.array([e.ids for e in encoded], dtype=np.int64),
                            "attention_mask": np.array([e.attention_mask for e in encoded], dtype=np.int64)}
                    names = {i.name for i in self.session.get_inputs()}
                    if "token_type_ids" in names:
                        feed["token_type_ids"] = np.array([e.type_ids for e in encoded], dtype=np.int64)
                    if set(feed) != names:
                        raise EmbeddingUnavailable("embedding_unexpected_inputs")
                    try:
                        hidden = self.session.run(None, feed)[0]
                    except Exception as exc:
                        raise EmbeddingUnavailable("embedding_inference_failed") from exc
                    self.inference_batches += 1
                    if hidden.ndim != 3 or hidden.shape[:2] != feed["input_ids"].shape or hidden.shape[2] != DIMENSION:
                        raise EmbeddingUnavailable("embedding_unexpected_shape")
                    mask = feed["attention_mask"][..., None]
                    pooled = (hidden * mask).sum(axis=1) / mask.sum(axis=1)
                    norms = np.linalg.norm(pooled, axis=1, keepdims=True)
                    if not np.isfinite(norms).all() or (norms <= 0).any():
                        raise EmbeddingUnavailable("embedding_invalid_vector")
                    for text, vector in zip(missing, (pooled / norms).tolist()):
                        self.cache[text_key(text)] = check_vector(vector)
                        if len(self.cache) > 512:
                            self.cache.popitem(last=False)
                for text in batch:
                    key = text_key(text)
                    vector = self.cache[key]
                    self.cache.move_to_end(key)
                    if self.record_vectors:
                        self.observed[key] = vector
                    result.append(vector)
            return result


class ReplayE5:
    """Replays saved numeric embeddings, not saved rankings or generated answers."""
    def __init__(self, vectors):
        self.vectors = vectors

    def encode(self, texts):
        try:
            return [check_vector(self.vectors[text_key(t)]) for t in texts]
        except KeyError as exc:
            raise EmbeddingUnavailable("embedding_replay_missing") from exc


def fused_order(lexical, dense):
    scores = {}
    by_id = {}
    for ranking in (lexical[:BRANCH_K], dense[:BRANCH_K]):
        for index, chunk in enumerate(ranking, 1):
            key = chunk["id"]
            by_id[key] = chunk
            scores[key] = scores.get(key, 0.) + 1. / (RRF_K + index)
    return [{**by_id[key], "relevance": scores[key], "retrieval_method": METHOD}
            for key in sorted(scores, key=lambda k: (-scores[k], k))]


class HybridRetriever:
    name = METHOD

    def __init__(self, encoder):
        self.encoder = encoder

    def rank(self, chunks, question, limit=200):
        parts = query_parts(question)
        chunks = list(chunks)
        if type(limit) is not int or not 1 <= limit <= 200 or len(chunks) > 200:
            raise ValueError("Hybrid candidate budget")
        if len({c["id"] for c in chunks}) != len(chunks):
            raise ValueError("Duplicate candidate identity")
        identifiers = {v.lower() for v in IDENTIFIER.findall(question)}
        allowed = {c["id"] for c in chunks if all(v in
            (c["title"] + " " + c.get("section", "") + " " + c["text"]).lower()
            for v in identifiers)}
        queues = []
        for part in parts:
            lexical = [c for c in rank_chunks(chunks, part, "bm25", len(chunks)) if c["id"] in allowed]
            if not lexical:
                queues.append([])
                continue

            pool = sorted(lexical, key=lambda c: c["id"])
            vectors = self.encoder.encode([passage(c) for c in pool])
            q = check_vector(self.encoder.encode(["query: " + part])[0])
            if len(vectors) != len(pool):
                raise EmbeddingUnavailable("embedding_inventory_changed")
            similarity = {c["id"]: sum(a * b for a, b in zip(q, check_vector(v)))
                          for c, v in zip(pool, vectors)}
            dense = sorted(pool, key=lambda c: (-similarity[c["id"]], c["id"]))
            queues.append(fused_order(lexical, dense))
        merged, seen = [], set()
        for index in range(max(map(len, queues), default=0)):
            for queue in queues:
                if index < len(queue) and queue[index]["id"] not in seen:
                    merged.append(queue[index])
                    seen.add(queue[index]["id"])
        return merged[:limit]

    def retrieve(self, chunks, question):
        return pack(self.rank(chunks, question))

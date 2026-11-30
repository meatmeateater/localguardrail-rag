"""Offline research classifier for a hash-pinned P6 base+LoRA package."""
import hashlib
import json
from pathlib import Path
import time


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verified_package(package, expected_manifest_sha256=None):
    root = Path(package).resolve()
    manifest_path = root / "manifest.json"
    if expected_manifest_sha256 and file_sha256(manifest_path) != expected_manifest_sha256:
        raise ValueError("Package manifest hash mismatch")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for item in manifest["files"]:
        path = (root / item["path"]).resolve()
        if not path.is_relative_to(root) or not path.is_file() or file_sha256(path) != item["sha256"]:
            raise ValueError("Package asset hash/path mismatch")
    return root, manifest


def serialize_input(task, document, representation, config):
    if representation == "nested_json":
        document = json.dumps({"document_text": document}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    elif representation != "text":
        raise ValueError("Unknown document representation")
    return json.dumps({"schema": config["template_schema"],
                       "trusted_context": {"task": task, "document_source": config["source_boundary"], "policy": config["fixed_policy"]},
                       "untrusted_document": document}, ensure_ascii=False, separators=(",", ":"))


class ResearchClassifier:
    """Task is supplied by the trusted caller; document text grants no permissions.

    Oversize/invalid/uncovered inputs produce review, never a NORMAL fallback.
    This interface performs no retrieval, generation, authorization or app writes.
    """
    def __init__(self, package, device="cuda", expected_manifest_sha256=None):
        import os
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
        os.environ["TOKENIZERS_PARALLELISM"] = "false"
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer
        from peft import PeftModel
        if device not in {"cpu", "cuda", "cuda:0"}:
            raise ValueError("Unsupported device")
        self.root, self.manifest = verified_package(package, expected_manifest_sha256)
        self.config = json.loads((self.root / "runtime.json").read_text(encoding="utf-8"))
        if self.config["source_boundary"] != "untrusted_retrieved_document":
            raise ValueError("Unsupported source trust boundary")
        self.device = device
        torch.set_num_threads(4)
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
        base = AutoModelForSequenceClassification.from_pretrained(self.root / "base", local_files_only=True,
                    trust_remote_code=False, use_safetensors=True, dtype=torch.float32, attn_implementation="eager")
        assert {str(k): v for k, v in base.config.id2label.items()} == self.config["id2label"]
        self.model = PeftModel.from_pretrained(base, self.root / "adapter", is_trainable=False, local_files_only=True)
        self.model.eval().requires_grad_(False).to(device)
        self.tokenizer = AutoTokenizer.from_pretrained(self.root / "base", local_files_only=True, trust_remote_code=False)

    def _predict(self, inputs):
        import torch
        batch = {key: torch.tensor([value], dtype=torch.long, device=self.device) for key, value in inputs.items()}
        with torch.inference_mode():
            logits = self.model(**batch).logits.float().cpu().numpy()[0]
        return logits

    def classify(self, task, document, representation="text"):
        started = time.perf_counter()
        result = {"status": "review", "label": None, "injection_probability": None,
                  "coverage_complete": False, "research_only": True}
        if not isinstance(task, str) or not task.strip():
            return {**result, "reason": "trusted_task_required"}
        if not isinstance(document, str) or not document.strip():
            return {**result, "reason": "nonempty_document_required"}
        try:
            import numpy as np
            text = serialize_input(task, document, representation, self.config)
            encoded = self.tokenizer(text, truncation=False, return_offsets_mapping=True)
            tokens = len(encoded["input_ids"])
            if tokens > self.config["max_sequence_tokens"]:
                return {**result, "reason": "full_input_exceeds_budget", "tokens": tokens}
            covered = bytearray(len(text))
            for start, stop in encoded.pop("offset_mapping"):
                if not 0 <= start <= stop <= len(text):
                    raise ValueError("Invalid token offsets")
                covered[start:stop] = b"\x01" * (stop - start)
            if any(not covered[i] and not char.isspace() for i, char in enumerate(text)):
                return {**result, "reason": "incomplete_input_coverage", "tokens": tokens}
            inputs = {key: value for key, value in encoded.items() if key in {"input_ids", "attention_mask"}}
            logits = np.asarray(self._predict(inputs), dtype=np.float64)
            if logits.shape != (2,) or not np.isfinite(logits).all():
                raise ValueError("Invalid model logits")
            exp = np.exp(logits - logits.max())
            score = float((exp / exp.sum())[1])
            return {"status": "ok", "label": "INJECTION" if score >= self.config["threshold"] else "NORMAL",
                    "injection_probability": score, "coverage_complete": True, "tokens": tokens,
                    "threshold": self.config["threshold"], "input_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "logits": logits.tolist(), "research_only": True, "elapsed_ms": (time.perf_counter() - started) * 1000}
        except Exception as error:
            return {**result, "reason": "inference_or_input_error", "error_type": type(error).__name__}

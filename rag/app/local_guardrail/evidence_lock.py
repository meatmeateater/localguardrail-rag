"""Evidence-only capability boundary; NOT a semantic prompt-injection classifier."""
from dataclasses import dataclass
import hashlib


from secure_it.scm_corpus import PRODUCT_ID



class EvidenceFault(ValueError):
    pass


def require(value, code):
    if not value:
        raise EvidenceFault(code)


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def strict_object(pairs):
    require(len({k for k, _ in pairs}) == len(pairs), "duplicate_key")
    return dict(pairs)


@dataclass(frozen=True)
class Evidence:
    id: str
    chunk_id: str
    document_id: str
    title: str
    section: str
    text: str
    start_char: int
    end_char: int
    url: str
    raw_spans: tuple

    def public(self):
        return {"id": self.id, "chunk_id": self.chunk_id, "title": self.title, "section": self.section,
                "text": self.text, "url": self.url, "text_sha256": digest(self.text),
                "raw_html_spans": [list(span) for span in self.raw_spans]}


class PinnedCatalog:
    def validate(self, item):
        expected = self.entries.get(item["id"])
        require(expected is not None, "unapproved_chunk")
        for key in ("document_id", "title", "section", "text", "start_char", "end_char"):
            require(item[key] == getattr(expected, key), "pinned_chunk_mismatch")
        info = item.get("provenance", {})
        require(item["version"] == 1 and info.get("url") == expected.url
                and info.get("manifest_sha256") == self.manifest_sha and info.get("review_sha256") == self.review_sha
                and info.get("snapshot_id") == self.snapshot_id and info.get("product_id") == PRODUCT_ID
                and info.get("text_sha256") == digest(expected.text), "pinned_provenance_mismatch")
        return expected


def render(entries):
    """All variable answer bytes originate in pinned evidence, never LLM prose."""
    return "文件原文引用（非自由生成；未執行任何業務操作）：\n\n" + "\n\n".join(
        f"[{i}] {e.title}\n{e.text}" for i, e in enumerate(entries, 1))

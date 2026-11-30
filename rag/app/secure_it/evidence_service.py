"""Scoped, read-only evidence answers with optional explicit injection inspection."""
import threading
import json
from contextlib import nullcontext

from fastapi import HTTPException
from pydantic import Field, StrictBool

from local_guardrail.evidence_lock import EvidenceFault, render
from .db import audit
from .schemas import StrictModel
from .scm_corpus import PRODUCT_ID
from .scm_scope import WarehouseContext, check_scope, check_documentation_scope, warehouse_assessment
from .support_catalog import resolve_selection
from .support_documents import revalidate_support_sources, search_support, source_bindings
from .support_policy import authorize, read_capability
from .support_schemas import ID_PATTERN
from typing import Literal


class EvidenceQuery(StrictModel):
    message: str = Field(min_length=1, max_length=500)
    customer_id: str = Field(pattern=ID_PATTERN)
    audience: Literal["internal", "customer"] = "internal"
    warehouse_context: WarehouseContext | None = None
    presentation: Literal["auto", "source_quotes"] = "auto"
    public_question: StrictBool = False


class EvidenceService:
    def __init__(self, store, catalog, selector=None, *, explainer=None, ranking="legacy_keyword", retrieval_backend=None,
                 injection_guard=None, scope_policy='legacy'):
        if selector is not None and explainer is not None:
            raise ValueError("Selector and explainer are separate modes")
        if ranking not in {"legacy_keyword", "bm25", "char_bigram"}:
            raise ValueError("Explicit deterministic ranker required")
        if scope_policy not in {'legacy', 'documentation'}:
            raise ValueError('unknown_scope_policy')
        self.scope_policy = scope_policy
        self.store, self.catalog, self.selector = store, catalog, selector
        self.explainer, self.ranking = explainer, ranking
        self.retrieval_backend = retrieval_backend
        self.injection_guard = injection_guard
        self._inspection = None
        self.capacity = threading.BoundedSemaphore(1)

    def search(self, principal, query, key):
        options = {"ranker": self.validated_rank} if self.retrieval_backend is not None or self._inspection is not None else {}
        return search_support(self.store, principal, query.message, query.customer_id, query.audience,
                              key, limit=200, ranking=self.ranking, **options)

    def validated_rank(self, chunks, query, limit):


        for item in chunks:
            self.catalog.validate(item)
        if self._inspection is not None:
            chunks = self._inspection.filter(chunks)
            if not chunks:
                return []
        if self.retrieval_backend is None:
            from .support_ranking import rank_chunks
            return rank_chunks(chunks, query, self.ranking, limit)
        if self._inspection is not None:
            self._inspection.retrieval_invoked = True
        return self.retrieval_backend(chunks, query, limit)

    def select_candidates(self, candidates):
        return self.retrieval_backend.select(candidates) if self.retrieval_backend is not None else candidates[:4]

    def binding(self, principal, query, revision=None):
        key, selection = resolve_selection(self.store, principal, query.customer_id, query.audience,
            product_id=PRODUCT_ID, snapshot_id=self.catalog.snapshot_id)
        with self.store.connect() as conn:
            current = authorize(conn, principal, query.customer_id, read_capability(query.audience), revision)
            row = conn.execute("SELECT manifest_sha256,review_sha256 FROM support_catalog WHERE tenant=? AND binding_key=?",
                               (principal.tenant, key)).fetchone()
        if (key != self.catalog.binding_key or row is None or row[0] != self.catalog.manifest_sha or row[1] != self.catalog.review_sha):
            raise HTTPException(409, "evidence_catalog_pin_changed")
        return key, current

    def ask(self, principal, query, request_id):
        if not self.capacity.acquire(blocking=False):
            raise HTTPException(429, "evidence_capacity_exceeded")
        try:
            scope = self.injection_guard.query_scope(query.public_question) if hasattr(self.injection_guard, "query_scope") else nullcontext()
            with scope:
                return self._ask(principal, query, request_id)
        except (EvidenceFault, json.JSONDecodeError, KeyError, TypeError):
            raise HTTPException(409, "evidence_integrity_failed") from None
        finally:
            self._inspection = None
            self.capacity.release()

    def _ask(self, principal, query, request_id):
        key, revision = self.binding(principal, query)
        base = {"policy": "evidence-lock-v1", "request_id": request_id, "local_research_only": True,
                "human_expert_approved": False, "license_applicability": "pending", "external_actions": [],
                "snapshot_id": self.catalog.snapshot_id, "free_generation": False,
                "answer_origin": "scope_policy", "model_called": False}
        applicability = warehouse_assessment(query.message, query.warehouse_context)
        base["applicability"] = applicability
        scope_checker = check_documentation_scope if self.scope_policy == 'documentation' else check_scope
        scope = scope_checker(query.message, query.warehouse_context)
        if scope:
            return {**base, "status": scope[0], "reason": scope[1], "answer": scope[2], "references": [], "selector_status": "not_run"}
        if self.injection_guard is not None:
            from .injection_boundary import RequestInspection, GUARD_MESSAGES
            self._inspection = RequestInspection(self.injection_guard, query.message)
            base["injection_info"] = self._inspection.info
            input_status = self._inspection.check_input()
            if input_status != "allow":
                reason = "input_injection_blocked" if input_status == "block" else "input_inspection_unavailable"
                return {**base, "status": "blocked" if input_status == "block" else "inspection_unavailable",
                    "reason": reason, "answer": GUARD_MESSAGES[reason], "references": [], "selector_status": "not_run"}
        candidates = self.search(principal, query, key)


        for item in candidates:
            self.catalog.validate(item)
        ranked = list(candidates)
        candidates = self.select_candidates(ranked)


        if self._inspection is not None and getattr(self.retrieval_backend,'catalog',None) is self.catalog:
            for item in candidates:self.catalog.validate(item)
            candidates=self._inspection.filter(candidates)
        if self.retrieval_backend is not None and (self._inspection is None or self._inspection.retrieval_invoked):
            base["retrieval_info"] = self.retrieval_backend.request_status()
        if not candidates:
            if self._inspection is not None and self._inspection.info["quarantined"]:
                from .injection_boundary import GUARD_MESSAGES
                return {**base, "status": "inspection_unavailable", "reason": "no_inspected_evidence",
                    "answer": GUARD_MESSAGES["no_inspected_evidence"], "references": [], "selector_status": "not_run"}
            return {**base, "status": "insufficient_context", "reason": "no_matching_evidence", "answer": "已核准文件沒有找到可引用片段。",
                    "references": [], "selector_status": "not_run"}
        chosen = [self.catalog.validate(item) for item in candidates]

        self.binding(principal, query, revision)
        with self.store.connect(write=True) as conn:
            revalidate_support_sources(conn, principal, query.customer_id, query.audience, key,
                                       source_bindings(candidates), expected_revision=revision)
            current = self.search(principal, query, key)
            for item in current:
                self.catalog.validate(item)
            if [(i["id"], i["text"]) for i in current] != [(i["id"], i["text"]) for i in ranked]:
                raise HTTPException(409, "evidence_candidates_changed")
            audit(conn, principal, request_id, "evidence_answer", {
                "policy": "evidence-lock-v1", "generator": "deterministic_retrieval",
                "source_count": len(chosen), **({"guard": self._inspection.info} if self._inspection else {}),
            })
        return {
            **base, "status": "answered", "reason": "pinned_source_quotes",
            "answer": render(chosen), "answer_origin": "source_quotes", "model_called": False,
            "selector_status": "deterministic_retrieval", "references": [item.public() for item in chosen],
            "answer_kind": "source_quotes", "free_generation": False,
            "explanation_status": "not_requested", "explanation_error": None,
            "explanation_points": [], "missing_information": [], "evidence_slots": [],
            "semantic_correctness_verified": False, "human_approved": False,
            "risk_note": "請依來源確認適用條件，並依組織流程處理實際業務。",
        }

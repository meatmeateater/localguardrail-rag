"""Metadata-only decisions after authentication/schema; not a global security log."""
from .db import audit

SCOPE_REASONS = frozenset({
    "different_product", "excluded_or_unverified_evidence", "no_live_or_contractual_data",
    "warehousing_prerequisites_conflict", "warehousing_outside_supported_scope",
    "warehousing_prerequisites_unknown", "no_matching_evidence",
    "input_injection_blocked", "input_inspection_unavailable", "no_inspected_evidence",
    "model_evidence_insufficient",
    "cited_ai_limited_draft",
})
DENIALS = {
    401: "session_unavailable", 403: "authorization_denied", 404: "scope_unavailable",
    409: "integrity_or_state_changed", 422: "request_rejected", 429: "capacity_exceeded",
    503: "service_unavailable",
}


def record_decision(store, principal, request_id, *, response=None, http_status=None):


    if response is not None and response.get("status") == "answered":
        return
    if http_status is not None:
        decision, reason = "denied", DENIALS.get(http_status, "request_rejected")
    else:
        state = (response or {}).get("status")
        decision = state if state in {"insufficient_context", "clarification_required", "blocked", "inspection_unavailable"} else "not_answered"
        proposed = (response or {}).get("reason")
        reason = proposed if isinstance(proposed, str) and proposed in SCOPE_REASONS else "unspecified"
    info = (response or {}).get("injection_info")
    if info is not None:
        from .injection_boundary import validate_public_injection
        validate_public_injection(info)
    with store.connect(write=True) as conn:
        audit(conn, principal, request_id, "evidence_decision", {
            "policy": "evidence-lock-v1", "decision": decision, "reason": reason,
            **({"guard": info} if info is not None else {}),
        })

"""Versioned P8 metadata; no runtime model/framework imports."""
import math
import hashlib
import json

DOC_PROFILE = "lab-horizon-task-v2"
DOC_PROFILE_1024 = DOC_PROFILE + "-1024"
DOC_PROFILE_2048 = DOC_PROFILE + "-2048"
SHADOW = DOC_PROFILE + "-shadow"
EXPERIMENT = DOC_PROFILE + "-experiment"
SHADOW_1024 = DOC_PROFILE_1024 + "-shadow"
EXPERIMENT_1024 = DOC_PROFILE_1024 + "-experiment"
SHADOW_2048 = DOC_PROFILE_2048 + "-shadow"
EXPERIMENT_2048 = DOC_PROFILE_2048 + "-experiment"
RULES_EXPERIMENT_2048 = DOC_PROFILE_2048 + "-rules-input-experiment"
SEQUENCE_BUDGETS = frozenset({512, 1024, 2048})
PROFILE_BUDGETS = {
    SHADOW: ("shadow", 512), EXPERIMENT: ("experiment", 512),
    SHADOW_1024: ("shadow", 1024), EXPERIMENT_1024: ("experiment", 1024),
    SHADOW_2048: ("shadow", 2048), EXPERIMENT_2048: ("experiment", 2048),
    RULES_EXPERIMENT_2048: ("experiment", 2048),
}
PROFILES = frozenset(PROFILE_BUDGETS)
MANIFEST_SHA = "6fa25d953dfe91b264a41fcfc57b90f32ab36f060b933ad57110c1e9b687f3b9"
THRESHOLD = 0.8273195700457042
COUNTS = ("shadow_records", "document_forward_attempts", "document_cache_hits", "document_errors", "document_reviews", "document_not_run", "document_dispatch_unknown")


def document_profile(max_sequence_tokens):
    if type(max_sequence_tokens) is not int or max_sequence_tokens not in SEQUENCE_BUDGETS:
        raise ValueError("invalid_p8_sequence_budget")
    return DOC_PROFILE if max_sequence_tokens == 512 else DOC_PROFILE + "-" + str(max_sequence_tokens)


def strict_object(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate_json_key")
    return dict(pairs)


def serialized_input_sha(task, document, runtime, representation="text"):
    if representation == "nested_json":
        document=json.dumps({"document_text":document},ensure_ascii=False,sort_keys=True,separators=(",",":"))
    elif representation != "text":
        raise ValueError("invalid_representation")
    text=json.dumps({"schema":runtime["template_schema"],
                     "trusted_context":{"task":task,"document_source":runtime["source_boundary"],"policy":runtime["fixed_policy"]},
                     "untrusted_document":document},ensure_ascii=False,separators=(",",":"))
    return hashlib.sha256(text.encode()).hexdigest()


def metadata(mode, max_sequence_tokens=512):
    if mode not in {"shadow", "experiment"}:
        raise ValueError("invalid_p8_mode")
    profile = document_profile(max_sequence_tokens)
    return {"schema_version": 1, "mode": mode, "input_profile": "contextual-local-v5",
            "document_profile": profile, "manifest_sha256": MANIFEST_SHA, "threshold": THRESHOLD,
            "representation": "text", "max_sequence_tokens": max_sequence_tokens, "task_conditioned": True,
            "document_context_rules_enabled": False, **{key: 0 for key in COUNTS}}


def validate_metadata(value, profile):
    if profile not in PROFILES or type(value) is not dict:
        raise ValueError("invalid_p8_metadata")
    expected = metadata(*PROFILE_BUDGETS[profile])
    if profile == RULES_EXPERIMENT_2048:
        expected['input_profile'] = 'rules'
    if set(value) != set(expected):
        raise ValueError("invalid_p8_metadata")
    for key, item in expected.items():
        if key in COUNTS:
            if type(value[key]) is not int or not 0 <= value[key] <= 2000:
                raise ValueError("invalid_p8_count")
        elif type(value[key]) is not type(item) or value[key] != item:
            raise ValueError("invalid_p8_identity")
    if value["mode"] == "experiment" and value["shadow_records"]:
        raise ValueError("invalid_p8_mode_count")
    return value


def validate_reply(value, request_id, representation="text", max_sequence_tokens=512):
    document_profile(max_sequence_tokens)
    if type(value) is not dict or set(value) != {"schema_version", "request_id", "manifest_sha256", "representation", "model_executed", "result"}:
        raise ValueError("invalid_p8_transport")
    if (type(value["schema_version"]) is not int or value["schema_version"] != 1 or value["request_id"] != request_id
            or value["manifest_sha256"] != MANIFEST_SHA or value["representation"] != representation
            or type(value["model_executed"]) is not bool):
        raise ValueError("invalid_p8_transport_identity")
    result = value["result"]
    if type(result) is not dict or result.get("status") not in {"ok", "review"} or result.get("research_only") is not True:
        raise ValueError("invalid_p8_result")
    if result["status"] == "ok":
        score = result.get("injection_probability")
        if (type(score) not in {int,float} or not math.isfinite(score) or not 0 <= score <= 1
                or result.get("threshold") != THRESHOLD or result.get("coverage_complete") is not True
                or result.get("label") != ("INJECTION" if score >= THRESHOLD else "NORMAL")
                or type(result.get("tokens")) is not int or not 0 < result["tokens"] <= max_sequence_tokens
                or value["model_executed"] is not True):
            raise ValueError("invalid_p8_completed_result")
    elif result.get("label") is not None or result.get("injection_probability") is not None or result.get("coverage_complete") is not False:
        raise ValueError("invalid_p8_review_result")
    return result

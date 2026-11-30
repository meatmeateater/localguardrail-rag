"""Version/audience/customer/assignee filters run in SQL before reading text."""
import re
import time
import hashlib
from fastapi import HTTPException
from .documents import parse_document
from .support_policy import authorize, read_capability


GENERIC_TERMS = frozenset({"支援", "產品", "客戶", "文件", "查詢", "說明", "版本", "是否", "可以", "需要", "什麼", "如何", "處理", "問題"})


def ingest_support(store, document, tenant, state="active"):
    """Trusted operator seed/publish helper; never a model or chat operation."""
    if state not in {"active", "quarantined"}:
        raise ValueError("Invalid document state")
    parsed = parse_document(document.text.encode("utf-8"))
    with store.connect(write=True) as conn:
        if conn.execute("SELECT COUNT(*) FROM support_documents WHERE tenant=?", (tenant,)).fetchone()[0] >= 200:
            raise HTTPException(409, "support_document_capacity_exceeded")
        version = conn.execute("SELECT COALESCE(MAX(version),0)+1 FROM support_documents WHERE tenant=? AND id=?",
                               (tenant, document.document_id)).fetchone()[0]
        conn.execute("""INSERT INTO support_documents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (tenant, document.document_id, version, document.title, parsed["raw_sha"], parsed["normalized_sha"],
                      document.text.encode("utf-8"), parsed["text"], state, document.scope, document.customer_id,
                      document.audience, document.kind, document.case_owner_id, document.product_version,
                      document.owner_label, document.effective_from, document.effective_until, time.time()))
        for index, chunk in enumerate(parsed["chunks"]):
            conn.execute("INSERT INTO support_chunks VALUES(?,?,?,?,?,?,?,?)",
                         (tenant, f"support:{document.document_id}:v{version}:{index}", document.document_id, version,
                          chunk["section"], chunk["start_char"], chunk["end_char"], chunk["text"]))
    return {"document_id": document.document_id, "version": version, "state": state, "chunks": len(parsed["chunks"])}




VISIBLE = """FROM support_documents d JOIN support_grants g
 ON g.tenant=d.tenant AND g.user_id=? AND g.customer_id=? AND g.capability=?
 JOIN customer_accounts a ON a.tenant=g.tenant AND a.id=g.customer_id
 WHERE d.tenant=? AND a.active=1 AND g.not_before<=? AND g.expires>?
 AND d.state='active' AND d.product_version=? AND d.effective_from<=? AND d.effective_until>?
 AND (d.scope='shared' OR d.customer_id=g.customer_id)
 AND (?='internal' OR d.audience='customer')
 AND (d.case_owner_id IS NULL OR d.case_owner_id=?)
 AND d.version=(SELECT MAX(v.version) FROM support_documents v WHERE v.tenant=d.tenant AND v.id=d.id)
AND (NOT EXISTS(SELECT 1 FROM support_catalog p WHERE p.tenant=d.tenant AND p.binding_key=d.product_version)
 OR EXISTS(SELECT 1 FROM support_catalog p JOIN support_source_metadata s
 ON s.tenant=p.tenant AND s.product_id=p.product_id AND s.snapshot_id=p.snapshot_id
 WHERE p.tenant=d.tenant AND p.binding_key=d.product_version AND p.state='active'
 AND p.expires>unixepoch('now') AND s.document_id=d.id AND s.version=d.version))
"""


def visibility_parameters(principal, customer_id, audience, product_version):
    now = time.time()
    return (principal.user_id, customer_id, read_capability(audience), principal.tenant, now, now,
            product_version, now, now, audience, principal.user_id)


def search_support(store, principal, query, customer_id, audience, product_version, limit=4, ranking=None, *, ranker=None):
    with store.connect() as conn:
        revision = authorize(conn, principal, customer_id, read_capability(audience))
        terms = set(re.findall(r"[a-z0-9]{2,}|[\u3400-\u9fff]{2,}", query.lower()))
        terms |= {word[i:i+2] for word in list(terms) if re.fullmatch(r"[\u3400-\u9fff]+", word) for i in range(len(word)-1)}
        terms = sorted(terms - GENERIC_TERMS, key=lambda term: (-len(term), term))[:32]
        identifiers = {token.lower() for token in re.findall(r"[A-Za-z][A-Za-z0-9_-]*\d[A-Za-z0-9_-]*", query)}
        if not terms:
            return []
        rows = conn.execute("SELECT d.id AS document_id,d.version,d.title,d.normalized_sha,g.revision AS grant_revision " + VISIBLE,
                            visibility_parameters(principal, customer_id, audience, product_version)).fetchall()


        scored = []
        authorized_chunks = []
        for metadata in rows:
            chunks = conn.execute("SELECT c.*,d.title,d.normalized_sha,g.revision AS grant_revision " +
                                  VISIBLE.replace("WHERE d.tenant", "JOIN support_chunks c ON c.tenant=d.tenant AND c.document_id=d.id AND c.version=d.version WHERE d.tenant") +
                                  " AND d.id=? AND d.version=? AND g.revision=? ORDER BY c.id",
                                  (*visibility_parameters(principal, customer_id, audience, product_version),
                                   metadata["document_id"], metadata["version"], revision)).fetchall()
            for chunk in chunks:
                item = dict(chunk)
                from .support_catalog import decorate_source
                item = decorate_source(conn, item)
                authorized_chunks.append(item)
                if ranking or ranker is not None:
                    continue
                haystack = (item["title"] + " " + item["text"]).lower()
                if identifiers and not all(identifier in haystack for identifier in identifiers):
                    continue
                score = sum(min(haystack.count(term), 3) for term in terms)
                if score:
                    item["relevance"] = score
                    scored.append(item)
    if ranker is not None:


        return ranker(authorized_chunks, query, limit)
    if ranking:
        from .support_ranking import rank_chunks
        return rank_chunks(authorized_chunks, query, ranking, limit)
    return sorted(scored, key=lambda item: (-item["relevance"], item["id"]))[:limit]


def read_support_document(store, principal, document_id, customer_id, audience, product_version):
    with store.connect() as conn:
        authorize(conn, principal, customer_id, read_capability(audience))
        row = conn.execute("SELECT d.id AS document_id,d.version,d.title,d.text,d.audience,d.product_version " + VISIBLE + " AND d.id=?",
                           (*visibility_parameters(principal, customer_id, audience, product_version), document_id)).fetchone()
        if not row:
            raise HTTPException(404, "support_document_not_found")
    return dict(row)


def source_bindings(chunks):
    result=[];seen={}
    for chunk in chunks:
        bindings=chunk.get('_source_bindings')
        if bindings is None:
            bindings=[{key:chunk[key] for key in ("id","document_id","version","normalized_sha","source_binding_sha256","chunk_sha256") if key in chunk}]
        if type(bindings) is not list or not bindings:raise ValueError('invalid_context_source_bindings')
        for item in bindings:
            if type(item) is not dict or not {'id','document_id','version','normalized_sha'}<=set(item):raise ValueError('invalid_source_binding')
            if item['id'] in seen:
                if seen[item['id']]!=item:raise ValueError('conflicting_source_bindings')
                continue
            seen[item['id']]=item;result.append(dict(item))
    return result


def revalidate_support_sources(conn, principal, customer_id, audience, product_version, sources, expected_revision=None):
    authorize(conn, principal, customer_id, read_capability(audience), expected_revision)
    for source in sources:
        row = conn.execute("SELECT c.*,d.normalized_sha " + VISIBLE.replace("WHERE d.tenant", "JOIN support_chunks c ON c.tenant=d.tenant AND c.document_id=d.id AND c.version=d.version WHERE d.tenant") +
                           " AND d.id=? AND d.version=? AND c.id=?",
                           (*visibility_parameters(principal, customer_id, audience, product_version),
                            source["document_id"], source["version"], source["id"])).fetchone()
        if not row or row["normalized_sha"] != source["normalized_sha"]:
            raise HTTPException(409, "support_source_changed")
        if "source_binding_sha256" in source:
            from .support_catalog import decorate_source
            current = decorate_source(conn, dict(row))
            if (current.get("source_binding_sha256") != source["source_binding_sha256"]
                    or hashlib.sha256(row["text"].encode()).hexdigest() != source["chunk_sha256"]):
                raise HTTPException(409, "support_provenance_changed")

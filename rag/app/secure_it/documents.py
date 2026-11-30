"""Provenance-preserving ingestion and ACL-first bounded keyword retrieval."""
import hashlib
import re
import time

from fastapi import HTTPException
from .db import audit
from .security import recheck


def parse_document(raw: bytes, size=400, overlap=80):
    if not raw or len(raw) > 65536 or not 0 <= overlap < size:
        raise ValueError("Invalid document size or chunk settings")
    text = raw.decode("utf-8", errors="strict").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip() or "\x00" in text:
        raise ValueError("Invalid document text")
    chunks, section = [], ""

    for match in re.finditer(r"\S[\s\S]*?(?=\n\s*\n|\Z)", text):
        start, end = match.span()
        heading = re.match(r"#{1,6}\s+([^\n]+)", match.group())
        if heading:
            section = heading.group(1)
        cursor = start
        while cursor < end:
            stop = min(cursor + size, end)
            chunks.append({"section": section, "start_char": cursor, "end_char": stop, "text": text[cursor:stop]})
            if stop == end:
                break
            cursor = stop - overlap
    return {"text": text, "raw_sha": hashlib.sha256(raw).hexdigest(),
            "normalized_sha": hashlib.sha256(text.encode("utf-8")).hexdigest(), "chunks": chunks}


def ingest(store, document, tenant, state="active", principal=None, request_id="seed"):
    parsed = parse_document(document.text.encode("utf-8"))
    with store.connect(write=True) as conn:
        if principal:
            recheck(conn, principal)
            if principal.role != "it_admin" or principal.tenant != tenant:
                raise HTTPException(403, "authorization_denied")
        count = conn.execute("SELECT COUNT(*) FROM documents WHERE tenant=?", (tenant,)).fetchone()[0]
        if count >= 200:
            raise HTTPException(409, "document_capacity_exceeded")
        version = conn.execute("SELECT COALESCE(MAX(version),0)+1 FROM documents WHERE tenant=? AND id=?",
                               (tenant, document.document_id)).fetchone()[0]
        conn.execute("INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (tenant, document.document_id, version, document.title, parsed["raw_sha"], parsed["normalized_sha"],
                      document.text.encode("utf-8"), parsed["text"], state, time.time()))
        for role in set(document.allowed_roles):
            conn.execute("INSERT INTO document_roles VALUES(?,?,?,?)", (tenant, document.document_id, version, role))
        for index, chunk in enumerate(parsed["chunks"]):
            chunk_id = f"{document.document_id}:v{version}:{index}"
            conn.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?)",
                         (tenant, chunk_id, document.document_id, version, chunk["section"], chunk["start_char"], chunk["end_char"], chunk["text"]))
        if principal:
            audit(conn, principal, request_id, "document_ingested", {"document_id": document.document_id, "version": version})
    return {"document_id": document.document_id, "version": version, "state": state,
            "raw_sha256": parsed["raw_sha"], "normalized_sha256": parsed["normalized_sha"], "chunks": len(parsed["chunks"])}


def search(store, principal, query: str, limit=4):
    terms = set(re.findall(r"[a-z0-9]{2,}|[\u3400-\u9fff]{2,}", query.lower()))
    terms |= {word[i:i+2] for word in list(terms) if re.fullmatch(r"[\u3400-\u9fff]+", word) for i in range(len(word)-1)}
    if not terms:
        return []
    terms = sorted(terms, key=lambda term: (-len(term), term))[:32]
    with store.connect() as conn:
        recheck(conn, principal)

        rows = conn.execute("""SELECT c.*,d.title FROM chunks c JOIN documents d
          ON d.tenant=c.tenant AND d.id=c.document_id AND d.version=c.version
          JOIN document_roles r ON r.tenant=d.tenant AND r.document_id=d.id AND r.version=d.version
          WHERE d.tenant=? AND r.role=? AND d.state='active'
          AND d.version=(SELECT MAX(v.version) FROM documents v WHERE v.tenant=d.tenant AND v.id=d.id)
          ORDER BY c.id LIMIT 10000""", (principal.tenant, principal.role)).fetchall()
    scored = []
    for row in rows:
        item = dict(row)
        haystack = (item["title"] + " " + item["text"]).lower()
        score = sum(min(haystack.count(term), 3) for term in terms)
        if score:
            item["relevance"] = score
            scored.append(item)
    return sorted(scored, key=lambda item: (-item["relevance"], item["id"]))[:limit]


def revalidate_sources(store, principal, chunks):

    with store.connect() as conn:
        recheck(conn, principal)
        for chunk in chunks:
            row = conn.execute("""SELECT 1 FROM documents d JOIN document_roles r
              ON r.tenant=d.tenant AND r.document_id=d.id AND r.version=d.version
              WHERE d.tenant=? AND d.id=? AND d.version=? AND r.role=? AND d.state='active'
              AND d.version=(SELECT MAX(v.version) FROM documents v WHERE v.tenant=d.tenant AND v.id=d.id)""",
                               (principal.tenant, chunk["document_id"], chunk["version"], principal.role)).fetchone()
            if not row:
                raise HTTPException(409, "source_authorization_changed")

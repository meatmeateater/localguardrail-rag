"""Trusted selection mapping. The historic version column holds an opaque FK for SCM."""
import hashlib
import json
import time
from fastapi import HTTPException
from .support_policy import authorize, read_capability


def resolve_selection(store, principal, customer_id, audience, product_version=None, product_id=None, snapshot_id=None):
    with store.connect() as conn:
        authorize(conn, principal, customer_id, read_capability(audience))
        if product_id is not None or snapshot_id is not None:
            if not product_id or not snapshot_id or product_version is not None:
                raise HTTPException(422, "invalid_product_selection")
            row = conn.execute("SELECT * FROM support_catalog WHERE tenant=? AND product_id=? AND snapshot_id=? AND state='active' AND expires>?",
                               (principal.tenant, product_id, snapshot_id, time.time())).fetchone()
            if not row:
                raise HTTPException(404, "product_snapshot_unavailable")
            return row["binding_key"], {"product_id": product_id, "snapshot_id": snapshot_id,
                "product_version": None, "vendor_product_version": None, "local_development_only": True,
                "public_release_approved": False, "license_applicability": "pending"}
        if not product_version or conn.execute("SELECT 1 FROM support_catalog WHERE tenant=? AND binding_key=?",
                                               (principal.tenant, product_version)).fetchone():
            raise HTTPException(422, "use_product_snapshot_selection_not_vendor_version")
        return product_version, {"product_version": product_version, "product_id": "synthetic-order-inventory", "snapshot_id": None}


def list_catalog(store, principal, customer_id, audience):
    from .support_documents import VISIBLE, visibility_parameters
    with store.connect() as conn:
        authorize(conn, principal, customer_id, read_capability(audience))
        rows = conn.execute("SELECT product_id,snapshot_id,title FROM support_catalog WHERE tenant=? AND state='active' AND expires>? ORDER BY product_id,snapshot_id",
                            (principal.tenant, time.time())).fetchall()
        choices = [{"product_id": r["product_id"], "snapshot_id": r["snapshot_id"], "product_version": None,
                    "label": r["title"] + " · 文件快照 " + r["snapshot_id"] + "（產品版未知／本機研究）"} for r in rows]

        versions = conn.execute("SELECT DISTINCT d.product_version FROM support_documents d WHERE d.tenant=? AND NOT EXISTS"
                                "(SELECT 1 FROM support_catalog c WHERE c.tenant=d.tenant AND c.binding_key=d.product_version)",
                                (principal.tenant,)).fetchall()
        for row in versions:
            version = row[0]
            visible = conn.execute("SELECT d.id " + VISIBLE + " LIMIT 1", visibility_parameters(principal, customer_id, audience, version)).fetchone()
            if visible:
                choices.append({"product_id": None, "snapshot_id": None, "product_version": version,
                                "label": "合成示範產品 · 產品版本 " + version})
    return choices


def decorate_source(conn, item):
    row = conn.execute("SELECT s.metadata_json,c.metadata_json,p.manifest_sha256,p.review_sha256 FROM support_source_metadata s "
                       "JOIN support_catalog p ON p.tenant=s.tenant AND p.product_id=s.product_id AND p.snapshot_id=s.snapshot_id "
                       "LEFT JOIN support_chunk_metadata c ON c.tenant=s.tenant AND c.chunk_id=? "
                       "WHERE s.tenant=? AND s.document_id=? AND s.version=?",
                       (item["id"], item["tenant"], item["document_id"], item["version"])).fetchone()
    if row:
        if row[1] is None:
            raise HTTPException(409, "support_chunk_provenance_missing")
        metadata, evidence = json.loads(row[0]), json.loads(row[1])
        if metadata["manifest_sha256"] != row[2] or metadata["review_sha256"] != row[3]:
            raise HTTPException(409, "support_catalog_provenance_changed")
        if hashlib.sha256(item["text"].encode()).hexdigest() != evidence["text_sha256"]:
            raise HTTPException(409, "support_chunk_integrity_changed")
        item["provenance"] = {**metadata, **evidence}
        item["source_binding_sha256"] = hashlib.sha256((row[0] + "\0" + row[1]).encode()).hexdigest()
        item["chunk_sha256"] = evidence["text_sha256"]
    return item

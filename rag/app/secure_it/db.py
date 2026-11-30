"""Small, transactional SQLite store. No schema or SQL is supplied by a model."""
from contextlib import contextmanager
from pathlib import Path
import json
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS users(
 id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
 tenant TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('employee','it_admin')),
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)));
CREATE TABLE IF NOT EXISTS sessions(
 token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
 csrf_hash TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS login_limits(key TEXT PRIMARY KEY, count INTEGER NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS documents(
 tenant TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL,
 title TEXT NOT NULL, raw_sha TEXT NOT NULL, normalized_sha TEXT NOT NULL,
 raw BLOB NOT NULL, text TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('active','quarantined')),
 created REAL NOT NULL, PRIMARY KEY(tenant,id,version));
CREATE TABLE IF NOT EXISTS document_roles(
 tenant TEXT NOT NULL, document_id TEXT NOT NULL, version INTEGER NOT NULL, role TEXT NOT NULL,
 PRIMARY KEY(tenant,document_id,version,role),
 FOREIGN KEY(tenant,document_id,version) REFERENCES documents(tenant,id,version));
CREATE TABLE IF NOT EXISTS chunks(
 tenant TEXT NOT NULL, id TEXT NOT NULL, document_id TEXT NOT NULL, version INTEGER NOT NULL,
 section TEXT NOT NULL, start_char INTEGER NOT NULL, end_char INTEGER NOT NULL, text TEXT NOT NULL,
 PRIMARY KEY(tenant,id), FOREIGN KEY(tenant,document_id,version) REFERENCES documents(tenant,id,version));
CREATE TABLE IF NOT EXISTS ticket_drafts(
 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), tenant TEXT NOT NULL,
 session_hash TEXT NOT NULL, arguments TEXT NOT NULL, digest TEXT NOT NULL,
 confirm_hash TEXT NOT NULL, expires REAL NOT NULL, consumed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS tickets(
 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), tenant TEXT NOT NULL,
 draft_id TEXT NOT NULL UNIQUE REFERENCES ticket_drafts(id), arguments TEXT NOT NULL,
 priority TEXT NOT NULL DEFAULT 'normal', created REAL NOT NULL, idempotency_key TEXT NOT NULL,
 UNIQUE(tenant,user_id,idempotency_key));
CREATE TABLE IF NOT EXISTS audit_events(
 id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL NOT NULL, tenant TEXT NOT NULL,
 user_id TEXT NOT NULL, request_id TEXT NOT NULL, event TEXT NOT NULL, details TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS audit_tenant ON audit_events(tenant,id);
CREATE INDEX IF NOT EXISTS ticket_owner ON tickets(tenant,user_id);
"""



SUPPORT_SCHEMA = """
CREATE UNIQUE INDEX IF NOT EXISTS users_tenant_identity ON users(tenant,id);
CREATE TABLE IF NOT EXISTS customer_accounts(
 tenant TEXT NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL,
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), PRIMARY KEY(tenant,id));
CREATE TABLE IF NOT EXISTS support_grants(
 tenant TEXT NOT NULL, user_id TEXT NOT NULL, customer_id TEXT NOT NULL,
 capability TEXT NOT NULL CHECK(capability IN ('support.read_internal','support.prepare_reply','support.create_case')),
 not_before REAL NOT NULL, expires REAL NOT NULL, revision TEXT NOT NULL,
 PRIMARY KEY(tenant,user_id,customer_id,capability), CHECK(expires>not_before),
 FOREIGN KEY(tenant,user_id) REFERENCES users(tenant,id),
 FOREIGN KEY(tenant,customer_id) REFERENCES customer_accounts(tenant,id));
CREATE TABLE IF NOT EXISTS support_documents(
 tenant TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL, title TEXT NOT NULL,
 raw_sha TEXT NOT NULL, normalized_sha TEXT NOT NULL, raw BLOB NOT NULL, text TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('active','quarantined')),
 scope TEXT NOT NULL CHECK(scope IN ('shared','customer')), customer_id TEXT,
 audience TEXT NOT NULL CHECK(audience IN ('internal','customer')),
 kind TEXT NOT NULL CHECK(kind IN ('product_manual','case_view','internal_note','customer_attachment')),
 case_owner_id TEXT, product_version TEXT NOT NULL, owner_label TEXT NOT NULL,
 effective_from REAL NOT NULL, effective_until REAL NOT NULL, created REAL NOT NULL,
 PRIMARY KEY(tenant,id,version), CHECK(effective_until>effective_from),
 CHECK((scope='shared' AND customer_id IS NULL) OR (scope='customer' AND customer_id IS NOT NULL)),
 CHECK((kind='case_view' AND case_owner_id IS NOT NULL AND scope='customer') OR (kind!='case_view' AND case_owner_id IS NULL)),
 CHECK(audience!='customer' OR kind IN ('product_manual','case_view')),
 FOREIGN KEY(tenant,customer_id) REFERENCES customer_accounts(tenant,id),
 FOREIGN KEY(tenant,case_owner_id) REFERENCES users(tenant,id));
CREATE TABLE IF NOT EXISTS support_chunks(
 tenant TEXT NOT NULL, id TEXT NOT NULL, document_id TEXT NOT NULL, version INTEGER NOT NULL,
 section TEXT NOT NULL, start_char INTEGER NOT NULL, end_char INTEGER NOT NULL, text TEXT NOT NULL,
 PRIMARY KEY(tenant,id), FOREIGN KEY(tenant,document_id,version) REFERENCES support_documents(tenant,id,version));
CREATE TABLE IF NOT EXISTS support_case_drafts(
 id TEXT PRIMARY KEY, tenant TEXT NOT NULL, user_id TEXT NOT NULL, customer_id TEXT NOT NULL,
 session_hash TEXT NOT NULL, arguments TEXT NOT NULL, digest TEXT NOT NULL, confirm_hash TEXT NOT NULL,
 expires REAL NOT NULL, consumed INTEGER NOT NULL DEFAULT 0, grant_revision TEXT NOT NULL,
 source_binding TEXT NOT NULL,
 FOREIGN KEY(tenant,user_id) REFERENCES users(tenant,id),
 FOREIGN KEY(tenant,customer_id) REFERENCES customer_accounts(tenant,id));
CREATE TABLE IF NOT EXISTS support_cases(
 id TEXT PRIMARY KEY, tenant TEXT NOT NULL, user_id TEXT NOT NULL, customer_id TEXT NOT NULL,
 draft_id TEXT NOT NULL UNIQUE REFERENCES support_case_drafts(id), arguments TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'submitted' CHECK(state='submitted'), created REAL NOT NULL,
 idempotency_key TEXT NOT NULL, UNIQUE(tenant,user_id,idempotency_key),
 FOREIGN KEY(tenant,user_id) REFERENCES users(tenant,id),
 FOREIGN KEY(tenant,customer_id) REFERENCES customer_accounts(tenant,id));
"""


SCM_SCHEMA = """
CREATE TABLE IF NOT EXISTS support_catalog(
 tenant TEXT NOT NULL, product_id TEXT NOT NULL, snapshot_id TEXT NOT NULL,
 binding_key TEXT NOT NULL, title TEXT NOT NULL, manifest_sha256 TEXT NOT NULL,
 review_sha256 TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('active','revoked')),
 expires REAL NOT NULL, local_development_only INTEGER NOT NULL CHECK(local_development_only=1),
 PRIMARY KEY(tenant,product_id,snapshot_id), UNIQUE(tenant,binding_key));
CREATE TABLE IF NOT EXISTS support_source_metadata(
 tenant TEXT NOT NULL, document_id TEXT NOT NULL, version INTEGER NOT NULL,
 product_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, metadata_json TEXT NOT NULL,
 PRIMARY KEY(tenant,document_id,version),
 FOREIGN KEY(tenant,document_id,version) REFERENCES support_documents(tenant,id,version),
 FOREIGN KEY(tenant,product_id,snapshot_id) REFERENCES support_catalog(tenant,product_id,snapshot_id));
CREATE TABLE IF NOT EXISTS support_chunk_metadata(
 tenant TEXT NOT NULL, chunk_id TEXT NOT NULL, metadata_json TEXT NOT NULL,
 PRIMARY KEY(tenant,chunk_id), FOREIGN KEY(tenant,chunk_id) REFERENCES support_chunks(tenant,id));
"""


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'").fetchone()
            versions = [r[0] for r in conn.execute("SELECT version FROM schema_version")] if exists else []
            if versions not in ([], [1], [2], [3]):
                raise RuntimeError("Unsupported database version")
            conn.execute("PRAGMA journal_mode=WAL")


            conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in (SCHEMA + SUPPORT_SCHEMA + SCM_SCHEMA).split(";"):
                    if statement.strip():
                        conn.execute(statement)
                conn.execute("DELETE FROM schema_version")
                conn.execute("INSERT INTO schema_version VALUES(3)")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    @contextmanager
    def connect(self, *, write=False):
        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except BaseException:
            if write:
                conn.rollback()
            raise
        finally:
            conn.close()


def audit(conn, principal, request_id: str, event: str, details: dict | None = None):

    allowed = {"decision", "reason", "guard", "generator", "policy", "duration_ms", "count", "document_id", "version", "ticket_id",
               "customer_id", "audience", "action", "case_id", "source_count", "stages"}
    details = details or {}
    if set(details) - allowed:
        raise ValueError("Audit details must use the metadata allowlist")
    conn.execute("INSERT INTO audit_events(created,tenant,user_id,request_id,event,details) VALUES(?,?,?,?,?,?)",
                 (time.time(), principal.tenant, principal.user_id, request_id, event,
                  json.dumps(details, ensure_ascii=False, allow_nan=False)))

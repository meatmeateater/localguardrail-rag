"""Trusted scoped support grants. Job titles, base admin roles and text grant nothing."""
import time
import uuid
import math
from fastapi import HTTPException
from .security import recheck

READ_INTERNAL = "support.read_internal"
PREPARE_REPLY = "support.prepare_reply"
CREATE_CASE = "support.create_case"
CAPABILITIES = frozenset({READ_INTERNAL, PREPARE_REPLY, CREATE_CASE})


def read_capability(audience):
    if audience not in {"internal", "customer"}:
        raise HTTPException(422, "invalid_audience")
    return READ_INTERNAL if audience == "internal" else PREPARE_REPLY


def grant_support(store, principal_id, tenant, customer_id, capability, not_before, expires):
    """Operator-only Python helper. Deliberately not exposed by any HTTP/tool API."""
    if capability not in CAPABILITIES or not all(math.isfinite(t) for t in (not_before, expires)) or not 0 <= not_before < expires:
        raise ValueError("Invalid support grant")
    revision = uuid.uuid4().hex
    with store.connect(write=True) as conn:
        conn.execute("""INSERT INTO support_grants VALUES(?,?,?,?,?,?,?)
          ON CONFLICT(tenant,user_id,customer_id,capability) DO UPDATE SET
          not_before=excluded.not_before,expires=excluded.expires,revision=excluded.revision""",
                     (tenant, principal_id, customer_id, capability, not_before, expires, revision))
    return revision


def authorize(conn, principal, customer_id, capability, expected_revision=None):
    recheck(conn, principal)
    if capability not in CAPABILITIES:
        raise HTTPException(403, "support_authorization_denied")
    now = time.time()
    row = conn.execute("""SELECT g.revision FROM support_grants g JOIN customer_accounts c
      ON c.tenant=g.tenant AND c.id=g.customer_id
      WHERE g.tenant=? AND g.user_id=? AND g.customer_id=? AND g.capability=?
      AND g.not_before<=? AND g.expires>? AND c.active=1""",
                       (principal.tenant, principal.user_id, customer_id, capability, now, now)).fetchone()
    if not row:

        raise HTTPException(403, "support_authorization_denied")
    if expected_revision is not None and row["revision"] != expected_revision:
        raise HTTPException(409, "support_authorization_changed")
    return row["revision"]


def list_customers(store, principal):
    with store.connect() as conn:
        recheck(conn, principal)
        now = time.time()
        rows = conn.execute("""SELECT c.id,c.name,g.capability FROM customer_accounts c JOIN support_grants g
          ON c.tenant=g.tenant AND c.id=g.customer_id WHERE g.tenant=? AND g.user_id=?
          AND g.not_before<=? AND g.expires>? AND c.active=1 ORDER BY c.id,g.capability""",
                            (principal.tenant, principal.user_id, now, now)).fetchall()
    customers = {}
    for row in rows:
        customers.setdefault(row["id"], {"customer_id": row["id"], "name": row["name"], "capabilities": []})["capabilities"].append(row["capability"])
    return list(customers.values())

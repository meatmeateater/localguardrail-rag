"""Dedicated read-only research demo; no upload, ticket or external-action route."""
from pathlib import Path
import sqlite3

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.staticfiles import StaticFiles

from .config import Settings
from .db import Store
from .evidence_service import EvidenceQuery, EvidenceService
from .evidence_decisions import record_decision
from .middleware import BoundaryMiddleware
from .schemas import Login
from .security import authenticate, login
from .support_policy import list_customers

ROOT = Path(__file__).resolve().parents[1]


def create_evidence_app(settings, catalog, selector=None, *, explainer=None, ranking="legacy_keyword", retrieval_backend=None,
                        injection_guard=None, scope_policy='legacy', max_body_bytes=8192):
    if type(max_body_bytes) is not int or max_body_bytes not in {8192, 65536}:
        raise ValueError('unsupported_evidence_body_limit')
    store = Store(settings.database)
    service = EvidenceService(store, catalog, selector, explainer=explainer, ranking=ranking,
                              retrieval_backend=retrieval_backend, injection_guard=injection_guard, scope_policy=scope_policy)
    app = FastAPI(title="Evidence-locked SCM research assistant", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.evidence_service = store, service
    app.add_middleware(BoundaryMiddleware, max_body_bytes=max_body_bytes)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse({"detail": "invalid_request", "request_id": request.state.request_id}, status_code=422)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return JSONResponse({"detail": exc.detail, "request_id": request.state.request_id}, status_code=exc.status_code)

    @app.exception_handler(sqlite3.Error)
    async def storage_error(request, exc):
        return JSONResponse({"detail": "storage_unavailable", "request_id": request.state.request_id}, status_code=503)

    def principal(request: Request):
        return authenticate(store, request.cookies.get(settings.session_cookie_name), request.headers.get("x-csrf-token"),
                            require_csrf=request.method not in {"GET", "HEAD"})

    @app.get("/health/ready")
    def ready():
        with store.connect() as conn:
            conn.execute("SELECT 1").fetchone()


        current_guard = service.injection_guard
        current_retrieval = service.retrieval_backend
        current_explainer = service.explainer
        current_selector = service.selector
        provider = current_explainer.public_status() if hasattr(current_explainer, "public_status") else None
        component = current_guard.model_readiness() if hasattr(current_guard, "model_readiness") else None
        active = getattr(current_guard, "mode", None) == "experiment"
        return {"ready": (isinstance(component, dict) and component.get("ready") is True) if active else True,
                "policy": "evidence-lock-v1", "runtime_id": getattr(app.state, "runtime_id", None),
                **({"p8_model": component} if component is not None else {}), "pinned_chunks": len(service.catalog.entries),
                "selector": "ollama_with_explicit_retrieval_fallback" if current_selector else "retrieval_only",
                "answer_mode": "cited_ai_draft" if current_explainer else "source_quotes",
                "ranker": current_retrieval.name if current_retrieval is not None else service.ranking,
                "baseline_ranker": service.ranking,
                "external_actions": [], "semantic_safety_certified": False, "text_provider": provider,
                "retrieval_backend": current_retrieval.public_status() if current_retrieval is not None else None,
                "injection_guard": current_guard.public_status() if current_guard is not None else
                    {"enabled": False, "profile": "none", "semantic_safety_certified": False}}

    @app.post("/auth/login")
    def do_login(body: Login, request: Request, response: Response):
        token, csrf = login(store, settings, body.username, body.password.get_secret_value(), request.client.host if request.client else "unknown")
        response.set_cookie(settings.session_cookie_name, token, max_age=settings.session_ttl, httponly=True,
                            secure=settings.cookie_secure, samesite="strict", path="/")
        return {"csrf_token": csrf}

    @app.post("/auth/logout")
    def do_logout(response: Response, p=Depends(principal)):
        with store.connect(write=True) as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (p.session_hash,))
        response.delete_cookie(settings.session_cookie_name, path="/")
        return {"logged_out": True}

    @app.get("/evidence/customers")
    def customers(p=Depends(principal)):
        return {"customers": list_customers(store, p), "synthetic_accounts": True}

    @app.post("/evidence/query")
    def query(body: EvidenceQuery, request: Request, p=Depends(principal)):
        try:
            result = service.ask(p, body, request.state.request_id)
        except HTTPException as exc:
            record_decision(store, p, request.state.request_id, http_status=exc.status_code)
            raise
        record_decision(store, p, request.state.request_id, response=result)
        return result

    @app.get("/")
    def index():
        return RedirectResponse("/project")

    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    return app

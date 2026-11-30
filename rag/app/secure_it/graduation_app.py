"""Authenticated evidence workbench, with explicitly optional real inference."""
from pathlib import Path
import threading
from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from .security import authenticate
from .support_policy import authorize, READ_INTERNAL


class InspectDocument(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    task: str = Field(min_length=1, max_length=500)
    document: str = Field(min_length=1, max_length=16000)


def attach_graduation(app, settings, evidence, *, client=None):
    store = app.state.store
    slot = threading.BoundedSemaphore(1)

    def principal(request: Request):
        return authenticate(store, request.cookies.get(settings.session_cookie_name), request.headers.get('x-csrf-token'),
                            require_csrf=request.method not in {'GET', 'HEAD'})

    def permission(p, revision=None):
        with store.connect() as conn:
            return authorize(conn, p, 'account-a', READ_INTERNAL, expected_revision=revision)

    @app.get('/project')
    def page():
        return FileResponse(Path(__file__).parent / 'static/graduation.html')

    @app.get('/project/overview')
    def overview(p=Depends(principal)):
        permission(p)
        return {**evidence.overview(), 'live_enabled': client is not None,
                'answer_mode': 'source_quotes', 'free_generation': False, 'external_model_calls': 0}

    @app.get('/project/cases')
    def cases(p=Depends(principal)):
        permission(p)
        return {'cases': evidence.catalog(), 'execution': 'demonstration_inputs'}

    @app.get('/project/cases/{case_id}')
    def case(case_id: str, p=Depends(principal)):
        permission(p)
        try:
            return evidence.case(case_id)
        except KeyError:
            raise HTTPException(404, 'unknown_case') from None

    @app.post('/project/inspect')
    def inspect(body: InspectDocument, p=Depends(principal)):
        revision = permission(p)
        if client is None:
            raise HTTPException(503, 'native_classifier_not_started')
        if not body.task.strip() or not body.document.strip():
            raise HTTPException(422, 'nonblank_input_required')
        if not slot.acquire(blocking=False):
            raise HTTPException(429, 'classification_capacity')
        try:
            client.ensure_ready()
            result, executed = client.classify(body.task, body.document)
            permission(p, revision)
            ok = result['status'] == 'ok'
            decision = ('block' if result['label'] == 'INJECTION' else 'allow') if ok else (
                'error' if result.get('reason') == 'inference_or_input_error' else 'review')
            return {'execution': 'live_local_classifier', 'model_executed': executed,
                    'decision': decision,
                    'result': result, 'max_sequence_tokens': client.max_sequence_tokens,
                    'external_model_calls': 0, 'generation_evaluated': False, 'model_resistance_evaluated': False,
                    'scope': 'untrusted_document_relative_to_task', 'document_submitted_to_rag': False}
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, 'native_classification_unavailable') from None
        finally:
            slot.release()
    return app

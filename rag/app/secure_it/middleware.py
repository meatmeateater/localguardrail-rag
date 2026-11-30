"""Bound transport input before JSON parsing; no wildcard cross-origin access."""
import uuid
import asyncio
import time
from urllib.parse import urlsplit
from starlette.responses import JSONResponse


class BoundaryMiddleware:
    def __init__(self, app, max_body_bytes=65536, body_timeout=10):
        self.app, self.max_body_bytes = app, max_body_bytes
        self.body_timeout = body_timeout

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request_id = uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        headers = dict(scope["headers"])

        async def secure_send(message):
            if message["type"] == "http.response.start":
                message["headers"] = list(message.get("headers", [])) + [
                    (b"x-request-id", request_id.encode()), (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"content-security-policy", b"default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")]
            await send(message)

        async def reject(code, reason):
            await JSONResponse({"detail": reason, "request_id": request_id}, status_code=code)(scope, receive, secure_send)

        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            return await reject(400, "invalid_content_length")
        if length < 0 or length > self.max_body_bytes:
            return await reject(413, "request_body_too_large")
        if scope["method"] not in {"GET", "HEAD", "OPTIONS"}:
            if b"origin" in headers:
                try:
                    origin = urlsplit(headers[b"origin"].decode("ascii"))
                    valid_origin = (origin.netloc == headers.get(b"host", b"").decode("ascii")
                                    and origin.scheme == scope.get("scheme", "http") and not origin.path
                                    and not origin.query and not origin.fragment)
                except (ValueError, UnicodeError):
                    valid_origin = False
                if not valid_origin:
                    return await reject(403, "cross_origin_request_denied")
            if headers.get(b"content-type", b"").split(b";")[0].lower() != b"application/json":
                return await reject(415, "application_json_required")
            if headers.get(b"content-encoding", b"identity") != b"identity":
                return await reject(415, "content_encoding_unsupported")
        body = bytearray()
        deadline = time.monotonic() + self.body_timeout
        while True:
            try:
                message = await asyncio.wait_for(receive(), timeout=max(0, deadline-time.monotonic()))
            except TimeoutError:
                return await reject(408, "request_body_timeout")
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > self.max_body_bytes:
                return await reject(413, "request_body_too_large")
            if not message.get("more_body", False):
                break
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, secure_send)

"""Single-instance, loopback-only worker for the immutable research package."""
import asyncio
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import re
import threading
import time

from .p8_contract import MANIFEST_SHA, THRESHOLD, document_profile, strict_object


class Worker:
    def __init__(self, package, *, device="cuda", max_sequence_tokens=512):
        document_profile(max_sequence_tokens)
        self.max_sequence_tokens = max_sequence_tokens
        self.package = Path(package).resolve()
        self.gate = threading.Lock()
        self.total_forwards = 0
        self.started = time.monotonic()
        self.ready = False


        manifest_path=self.package/"manifest.json"
        if hashlib.sha256(manifest_path.read_bytes()).hexdigest()!=MANIFEST_SHA:
            raise ValueError("p8_manifest_mismatch")
        manifest=json.loads(manifest_path.read_text(),object_pairs_hook=strict_object)
        for item in manifest["files"]:
            path=(self.package/item["path"]).resolve()
            if not path.is_relative_to(self.package) or not path.is_file():
                raise ValueError("p8_asset_path")
            digest=hashlib.sha256()
            with path.open("rb") as stream:
                for part in iter(lambda:stream.read(1024*1024),b""):digest.update(part)
            if digest.hexdigest()!=item["sha256"]:raise ValueError("p8_asset_hash")
        spec = importlib.util.spec_from_file_location("p8_frozen_inference", self.package / "inference.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        root, manifest = module.verified_package(self.package, MANIFEST_SHA)
        self.assets = [self.package / "manifest.json"] + [self.package / f["path"] for f in manifest["files"]]
        self.initial_stats = self.stats()
        owner = self

        class CountedClassifier(module.ResearchClassifier):
            def _predict(self, inputs):
                owner.total_forwards += 1
                return super()._predict(inputs)

        self.classifier = CountedClassifier(root, device=device, expected_manifest_sha256=MANIFEST_SHA)
        self.device = device
        assert self.classifier.config["threshold"] == THRESHOLD
        assert self.classifier.config["max_sequence_tokens"] == 512
        self.classifier.config = {**self.classifier.config, "max_sequence_tokens": max_sequence_tokens}
        smoke = self.classifier.classify("摘要文件。", "這是本機模型啟動的合成測試文字。")
        assert smoke["status"] == "ok" and smoke["coverage_complete"] is True
        self.ensure_current()
        self.ready = True

    def stats(self):
        return tuple((str(p),p.stat().st_size,p.stat().st_mtime_ns) for p in self.assets)

    def ensure_current(self):
        if (self.stats() != self.initial_stats or hashlib.sha256((self.package / "manifest.json").read_bytes()).hexdigest() != MANIFEST_SHA):
            self.ready = False
            raise ValueError("p8_package_changed")

    def health(self):
        self.ensure_current()
        import torch
        return {"schema_version":1,"ready":self.ready,"busy":self.gate.locked(),"profile":document_profile(self.max_sequence_tokens),
                "manifest_sha256":MANIFEST_SHA,"threshold":THRESHOLD,"representation":"text",
                "representations":["text","nested_json"],
                "max_sequence_tokens":self.max_sequence_tokens,"source_boundary":"untrusted_retrieved_document",
                "template_schema":"localguardrail.task_document.v1","device":self.device,"dtype":"float32",
                "total_forward_attempts":self.total_forwards,"research_only":True,
                "peak_allocated_MiB":torch.cuda.max_memory_allocated()/2**20 if self.device.startswith("cuda") else None,
                "peak_reserved_MiB":torch.cuda.max_memory_reserved()/2**20 if self.device.startswith("cuda") else None}

    def predict(self, body):
        self.ensure_current()
        before = self.total_forwards
        result = self.classifier.classify(body["task"],body["document"],representation=body["representation"])
        self.ensure_current()
        return {"schema_version":1,"request_id":body["request_id"],"manifest_sha256":MANIFEST_SHA,
                "representation":body["representation"],"model_executed":self.total_forwards>before,"result":result}


async def serve(package, *, token, port, device="cuda", max_sequence_tokens=512):
    from aiohttp import web
    if not re.fullmatch(r"[0-9a-f]{64}",token) or not 1024 <= port <= 65535:
        raise ValueError("invalid_p8_server_configuration")

    worker = Worker(package,device=device,max_sequence_tokens=max_sequence_tokens)

    @web.middleware
    async def authenticate(request, handler):
        supplied=request.headers.get("x-p8-token","")
        if not re.fullmatch(r"[0-9a-f]{64}",supplied) or not hmac.compare_digest(supplied,token):
            return web.json_response({"error":"unauthorized"},status=401)
        if request.remote not in {"127.0.0.1","::1"}:
            return web.json_response({"error":"loopback_required"},status=403)
        return await handler(request)

    async def ready(request):
        try:
            return web.json_response(worker.health())
        except Exception:
            return web.json_response({"ready":False,"reason":"package_or_model_unavailable"},status=503)

    async def classify(request):
        try:
            body = await request.json(loads=lambda raw:json.loads(raw,object_pairs_hook=strict_object))
            if (type(body) is not dict or set(body)!={"request_id","task","document","representation"}
                    or type(body["request_id"]) is not str or not re.fullmatch(r"[0-9a-f]{32}",body["request_id"])
                    or type(body["task"]) is not str or len(body["task"])>500
                    or type(body["document"]) is not str or len(body["document"])>16000
                    or body["representation"] not in {"text","nested_json"}):
                raise ValueError("invalid_payload")
        except Exception:
            return web.json_response({"error":"invalid_payload"},status=422)
        if not worker.gate.acquire(blocking=False):
            return web.json_response({"error":"capacity_exceeded"},status=429)
        future = asyncio.create_task(asyncio.to_thread(worker.predict,body))


        def completed(task):
            worker.gate.release()
            if not task.cancelled():
                task.exception()
        future.add_done_callback(completed)
        try:
            return web.json_response(await asyncio.shield(future))
        except asyncio.CancelledError:
            raise
        except Exception:
            return web.json_response({"error":"inference_unavailable"},status=503)

    app = web.Application(middlewares=[authenticate],client_max_size=65536)
    app.router.add_get("/health/ready",ready)
    app.router.add_post("/classify",classify)
    runner = web.AppRunner(app,access_log=None,handler_cancellation=True)
    await runner.setup()
    site = web.TCPSite(runner,"127.0.0.1",port)
    await site.start()
    print(json.dumps({"event":"p8_worker_ready","pid":os.getpid(),"url":f"http://127.0.0.1:{port}",**worker.health()}),flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()

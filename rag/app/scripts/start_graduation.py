"""Run the local document workbench and its inference process."""

import argparse
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
import uuid


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def check_port(port):
    if not 1024 <= port <= 65535:
        raise ValueError("Invalid loopback port")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", port))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8912)
    parser.add_argument("--worker-port", type=int, default=8913)
    args = parser.parse_args()
    if args.port == args.worker_port:
        parser.error("The web server and inference process need distinct ports.")
    check_port(args.port)
    check_port(args.worker_port)
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      PYTHONDONTWRITEBYTECODE="1", HF_HUB_DISABLE_TELEMETRY="1",
                      TOKENIZERS_PARALLELISM="false")

    from secure_it.config import Settings
    from secure_it.graduation_app import attach_graduation
    from secure_it.graduation_evidence import GraduationEvidence
    from secure_it.graduation_runtime import GraduationCorpus, build_live_app, seed_graduation
    from secure_it.p8_client import P8Client
    import uvicorn

    evidence = GraduationEvidence(ROOT / "datasets" / "demo")
    documents = evidence.data["rag_sources"]["documents"]
    catalog = GraduationCorpus(evidence.data["rag_sources"])
    run = ROOT / "runtime" / "graduation" / uuid.uuid4().hex[:12]
    run.mkdir(parents=True, exist_ok=False)
    settings = Settings(database=run / "project.sqlite3", session_cookie_name="secure_it_p8_session")
    password = seed_graduation(settings.database, catalog, documents)
    credentials = run / "credentials.json"
    credentials.write_text(json.dumps({"username": "graduation-demo", "password": password}), encoding="utf-8")

    token = secrets.token_hex(32)
    token_file = run / "worker-token.json"
    token_file.write_text(json.dumps({"token": token}), encoding="utf-8")
    package = ROOT / "local_guardrail" / "models" / "v2"
    embedding = ROOT / "runtime" / "models" / "e5-small-761b726"
    with (run / "worker.log").open("w", encoding="utf-8") as log:
        worker = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "scripts" / "graduation_worker.py"),
             "--package", str(package), "--token-file", str(token_file),
             "--port", str(args.worker_port), "--device", "cpu", "--owner-pid", str(os.getpid())],
            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        client = None
        try:
            client = P8Client(f"http://127.0.0.1:{args.worker_port}", token, package,
                              device="cpu", max_sequence_tokens=2048)
            deadline = time.monotonic() + 180
            while worker.poll() is None:
                try:
                    client.ensure_ready(timeout=2)
                    break
                except Exception:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f"Inference startup timed out. See {log.name}") from None
                    time.sleep(0.5)
            else:
                raise RuntimeError(f"Inference startup failed. See {log.name}")
            app = build_live_app(settings, evidence, client, package, embedding)
            app.state.runtime_id = run.name
            attach_graduation(app, settings, evidence, client=client)
            print(f"工作台 http://127.0.0.1:{args.port}/project", flush=True)
            print(f"登入資料 {credentials}", flush=True)
            uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)
        finally:
            if client is not None:
                client.close()
            if worker.poll() is None:
                worker.terminate()
                try:
                    worker.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait(timeout=10)


if __name__ == "__main__":
    main()

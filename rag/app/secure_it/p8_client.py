"""Fixed-origin local transport. No retries, proxy, redirects or model selection."""
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
import uuid

import httpx

from .p8_contract import MANIFEST_SHA,THRESHOLD,document_profile,serialized_input_sha,strict_object,validate_reply


class P8Client:
    def __init__(self, url, token, package, *, representation="text", transport=None,device="cuda",max_sequence_tokens=512):
        document_profile(max_sequence_tokens)
        self.max_sequence_tokens=max_sequence_tokens
        parsed=urlsplit(url)
        if (parsed.scheme!="http" or parsed.hostname!="127.0.0.1" or parsed.username or parsed.password
                or parsed.path not in {"","/"} or parsed.query or parsed.fragment
                or not parsed.port or not 1024<=parsed.port<=65535
                or not re.fullmatch(r"[0-9a-f]{64}",token)
                or representation not in {"text","nested_json"}):
            raise ValueError("invalid_p8_client_configuration")
        self.package=Path(package).resolve()
        raw=(self.package/"manifest.json").read_bytes()
        if hashlib.sha256(raw).hexdigest()!=MANIFEST_SHA:raise ValueError("p8_manifest_mismatch")
        manifest=json.loads(raw,object_pairs_hook=strict_object)
        expected=next(x["sha256"] for x in manifest["files"] if x["path"]=="runtime.json")
        runtime=(self.package/"runtime.json").read_bytes()
        if hashlib.sha256(runtime).hexdigest()!=expected:raise ValueError("p8_runtime_mismatch")
        self.runtime=json.loads(runtime,object_pairs_hook=strict_object)
        self.runtime_sha256=expected if max_sequence_tokens==512 else hashlib.sha256((expected+":max_sequence_tokens="+str(max_sequence_tokens)).encode()).hexdigest()
        self.representation,self.device=representation,device
        self.http=httpx.Client(base_url=url,headers={"x-p8-token":token},timeout=10,trust_env=False,follow_redirects=False,transport=transport)
        self.last_health=None

    def close(self):self.http.close()

    def ensure_ready(self,timeout=10):
        response=self.http.get("/health/ready",timeout=min(10,timeout));response.raise_for_status()
        data=json.loads(response.content,object_pairs_hook=strict_object)
        expected={"schema_version":1,"ready":True,"profile":document_profile(self.max_sequence_tokens),"manifest_sha256":MANIFEST_SHA,
                  "threshold":THRESHOLD,"max_sequence_tokens":self.max_sequence_tokens,"source_boundary":"untrusted_retrieved_document",
                  "template_schema":"localguardrail.task_document.v1","device":self.device,"dtype":"float32","research_only":True}
        if (type(data) is not dict or any(type(data.get(k)) is not type(v) or data[k]!=v for k,v in expected.items())
                or self.representation not in data.get("representations",[])):
            raise ValueError("p8_readiness_mismatch")
        self.last_health=data
        return data

    def classify(self,task,document,timeout=10):
        request_id=uuid.uuid4().hex
        response=self.http.post("/classify",json={"request_id":request_id,"task":task,"document":document,"representation":self.representation},timeout=min(10,timeout))
        response.raise_for_status()
        envelope=json.loads(response.content,object_pairs_hook=strict_object)
        result=validate_reply(envelope,request_id,self.representation,self.max_sequence_tokens)
        if result["status"]=="ok" and result.get("input_sha256")!=serialized_input_sha(task,document,self.runtime,self.representation):
            raise ValueError("p8_input_binding_mismatch")
        return result,envelope["model_executed"]

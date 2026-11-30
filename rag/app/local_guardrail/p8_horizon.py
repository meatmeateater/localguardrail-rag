"""Task-conditioned document arm; v5 remains the fixed input guard."""
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import threading

import httpx

from secure_it.guardrails import Budget,Decision
from secure_it.p8_contract import DOC_PROFILE,MANIFEST_SHA,THRESHOLD,document_profile,metadata


def digest(text):return hashlib.sha256(text.encode("utf-8",errors="strict")).hexdigest()


@dataclass(frozen=True)
class P8Inspection:
    decision:Decision
    text_sha256:str
    task_sha256:str
    source:str
    model_executed:bool=False
    document_model:str=DOC_PROFILE

    def public(self):
        return {"schema_version":1,"decision":self.decision.public(),"text_sha256":self.text_sha256,
                "task_sha256":self.task_sha256,"source":self.source,"model_executed":self.model_executed,
                "document_model":self.document_model,"research_only":True}


class P8HorizonGuard:
    def __init__(self,*,mode,base,client=None,shadow_file=None,max_sequence_tokens=512):
        if mode not in {"shadow","experiment"} or (mode=="experiment" and (client is None or client.representation!="text")):
            raise ValueError("invalid_p8_guard_configuration")
        self.mode,self.base,self.client=mode,base,client
        document_profile(max_sequence_tokens)
        if client is not None and getattr(client,"max_sequence_tokens",512)!=max_sequence_tokens:
            raise ValueError("p8_client_budget_mismatch")
        self.max_sequence_tokens=max_sequence_tokens
        self.document_model=document_profile(max_sequence_tokens)
        self.profile=self.document_model+"-"+mode
        self.shadow_file=Path(shadow_file).resolve() if shadow_file else None
        if mode=="shadow" and self.shadow_file is None:raise ValueError("shadow_journal_required")
        self._context=ContextVar("p8_query_stats",default=None)
        self._cache=OrderedDict();self._cache_lock=threading.RLock()
        self._source_hash=digest(Path(__file__).read_text(encoding="utf-8"))
        self.revision=digest(self._source_hash+base.revision+MANIFEST_SHA+mode+str(max_sequence_tokens))

    @contextmanager
    def query_scope(self,public_question):
        token=self._context.set(metadata(self.mode,self.max_sequence_tokens))
        try:yield
        finally:self._context.reset(token)

    def _bump(self,key):
        value=self._context.get()
        if value is not None:value[key]+=1

    def p8_info(self):return dict(self._context.get() or metadata(self.mode,self.max_sequence_tokens))

    def public_status(self):
        return {**self.base.public_status(),"profile":self.profile,"revision":self.revision,
                "backend":"p8_document_model_with_fixed_v5_input","context_rules_enabled":True,
                "task_aware_document_model":True,"research_only":True,"p8":self.p8_info()}

    def ensure_current(self):
        self.base.ensure_current()
        if digest(Path(__file__).read_text(encoding="utf-8"))!=self._source_hash:raise ValueError("p8_adapter_changed")
        if self.mode=="experiment":
            try:
                self.client.ensure_ready()
            except Exception:



                raise ValueError("p8_worker_unavailable") from None

    def model_readiness(self):
        if self.client is None:return {"ready":False,"reason":"shadow_capture_only"}
        try:return self.client.ensure_ready()
        except Exception:return {"ready":False,"reason":"p8_worker_unavailable"}

    def inspect(self,text,*,source,task,budget=None):
        budget=budget or Budget(300,120000)
        if source=="input":return self.base.inspect(text,source=source,task=task,budget=budget)
        if source!="retrieved_document":
            return P8Inspection(Decision("error","unsupported_p8_scope",backend=self.profile),"","",source,document_model=self.document_model)
        if self.mode=="shadow":
            result=self.base.inspect(text,source=source,task=task,budget=budget)

            try:
                if self.shadow_file.exists() and self.shadow_file.stat().st_size>8*1024*1024:
                    raise ValueError("shadow_capacity")
                self.shadow_file.parent.mkdir(parents=True,exist_ok=True)
                with self.shadow_file.open("a",encoding="utf-8") as stream:
                    stream.write(json.dumps({"task":task,"document":text,"source":source,"task_sha256":digest(task),
                                             "document_sha256":digest(text),"legacy_decision":result.decision.public(),
                                             "p8_status":"not_run","manifest_sha256":MANIFEST_SHA},ensure_ascii=False)+"\n")
                self._bump("shadow_records")
            except Exception:self._bump("document_not_run")
            return result
        text_sha,task_sha="",""
        executed=False
        dispatched=False
        reply_received=False
        try:
            if type(text) is not str or not text.strip() or len(text)>16000 or type(task) is not str or not task.strip() or len(task)>500:
                raise ValueError("invalid_p8_input")
            text_sha,task_sha=digest(text),digest(task)
            budget.consume(text)
            self.base.ensure_current()
            if digest(Path(__file__).read_text(encoding="utf-8"))!=self._source_hash:raise ValueError("p8_adapter_changed")
            self.client.ensure_ready(timeout=budget.remaining())
            key=(task_sha,text_sha,source,MANIFEST_SHA,self.client.runtime_sha256,"text",THRESHOLD,"whole_input_no_window_v1")
            with self._cache_lock:
                cached=self._cache.get(key)
                if cached is not None:self._cache.move_to_end(key)
            if cached is not None:
                self._bump("document_cache_hits")
                budget.remaining()
                return P8Inspection(cached,text_sha,task_sha,source,False,self.document_model)
            dispatched=True
            raw,executed=self.client.classify(task,text,timeout=budget.remaining())
            reply_received=True
            if executed:self._bump("document_forward_attempts")
            budget.remaining()
            if raw["status"]=="ok":
                decision=Decision("block" if raw["label"]=="INJECTION" else "allow","p8_document_classification",
                                  raw["injection_probability"],True,self.profile)
                with self._cache_lock:
                    self._cache[key]=decision
                    while len(self._cache)>256:self._cache.popitem(last=False)
            elif raw.get("reason")=="inference_or_input_error":
                self._bump("document_errors")
                decision=Decision("error","p8_inference_error",backend=self.profile)
            else:
                self._bump("document_reviews")
                decision=Decision("review",str(raw.get("reason","p8_review")),backend=self.profile)
            return P8Inspection(decision,text_sha,task_sha,source,executed,self.document_model)
        except httpx.TimeoutException:
            self._bump("document_errors")
            if dispatched and not reply_received:self._bump("document_dispatch_unknown")
            reason="p8_worker_timeout"
        except Exception:
            self._bump("document_errors")
            if dispatched and not reply_received:self._bump("document_dispatch_unknown")
            reason="p8_worker_or_contract_unavailable"
        return P8Inspection(Decision("error",reason,backend=self.profile),text_sha,task_sha,source,executed,self.document_model)

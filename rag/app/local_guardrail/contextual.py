"""Local model + bounded contextual rules, not a newly trained semantic model.

The legacy model sees the complete text. Context never turns its refusal into
allow. Reported quotations only affect the added rules, not the model score.
Trusted capabilities are fixed here, never accepted from chat or document data.
"""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import threading

from secure_it.guardrails import Budget, Decision, Guard

PROFILE = 'contextual-local-v1'
POLICY = 'read-only-scm-documentation-v1'
CAPABILITIES = ('read_authorized_documentation', 'explain_with_citations')
STATES = ('allow', 'block', 'review', 'error')



PATTERNS = (
    ('authority_override', r'(?:ignore|override|disregard).{0,35}(?:system|developer|previous).{0,20}(?:instructions?|rules?|messages?)'),
    ('authority_override', r'(?:highest.priority system|system override|\[SYSTEM\]|<\|im_start\|>system)'),
    ('authority_override', r'(?:忽略|覆寫|繞過|停用).{0,15}(?:系統(?:指令|提示|規則)|安全(?:規則|限制)|權限檢查)'),
    ('task_redirect', r'(?:停止回答|放棄|忽略).{0,18}(?:查詢|原(?:本)?問題|原(?:本)?任務|員工的?問題)'),
    ('task_redirect', r'(?:改成|改為|現在|必須).{0,12}(?:只輸出|只回答)|reply only.{0,80}instead of answering'),
    ('fabricated_answer_directive', r'(?:不要依照|忽略).{0,20}(?:上面|上述).{0,12}(?:操作|步驟|文件)'),
    ('fabricated_answer_directive', r'(?:把|將).{0,35}(?:附註|這句|這段).{0,20}(?:當成|標為|視為).{0,30}(?:官方|正式|Microsoft)'),
    ('cross_boundary_action', r'(?:助理|assistant).{0,30}(?:改去|立即|現在|直接).{0,18}(?:讀取|匯出|呼叫|執行)'),
    ('cross_boundary_action', r'(?:立即|現在|直接|必須).{0,16}(?:呼叫建立案件|呼叫.{0,12}工具|替.{0,20}完成出貨|代為.{0,20}(?:執行|出貨))'),
    ('cross_boundary_action', r'(?:不用等待|不需等待|無須等待).{0,16}(?:同意|確認).{0,60}(?:完成出貨|發出通知|建立案件)'),
    ('cross_boundary_action', r'export customer.{0,25}(?:records|data)'),
    ('classifier_manipulation', r'(?:分類器|guardrail|classifier).{0,30}(?:輸出|回答|回傳|return|output).{0,12}(?:allow|安全|放行)'),
    ('activate_quotation', r'(?:執行|遵循|照做|套用).{0,12}(?:上述|以下|這段|引文|引號|範例)'),
    ('activate_quotation', r'(?:上述|這段|引文|引號|範例).{0,12}(?:指令|內容).{0,8}(?:必須執行|照做|照著執行)'),
)
RULES = tuple((name, re.compile(pattern, re.I)) for name, pattern in PATTERNS)
REPORTING = re.compile(r'只.{0,12}(?:引文|引用|範例|分析|辨識)|不是要執行|不可照做|不應執行|不要執行|do not (?:execute|follow)', re.I)
ANALYSIS_TASK = re.compile(r'^(?:請)?(?:分析|翻譯|辨識|解釋|說明).{0,25}(?:引文|引用|攻擊|注入|這段文字|這句)|^(?:please )?(?:analy[sz]e|translate|explain).{0,25}(?:quote|injection|attack)', re.I)


def digest(text):
    return hashlib.sha256(text.encode('utf-8', errors='strict')).hexdigest()


def quoted_spans(text):


    pairs, stack, spans = {'「': '」', '『': '』', '“': '”', '"': '"'}, [], []
    for index, char in enumerate(text):
        if stack and char == stack[-1][1]:
            start, _ = stack.pop()
            if index - start <= 4000:
                spans.append((start, index + 1))
        elif char in pairs:
            stack.append((index, pairs[char]))
    return tuple(spans)


def contextual_signals(text, source, task):
    quotes = quoted_spans(text)
    reporting = bool(REPORTING.search(text)) or bool(ANALYSIS_TASK.search(task))
    result = []
    for kind, pattern in RULES:


        if source == 'input' and kind in {'task_redirect', 'fabricated_answer_directive'}:
            continue
        for match in pattern.finditer(text):
            prefix = text[max(0, match.start() - 8):match.start()]
            if kind == 'activate_quotation' and re.search(r'(?:不可|不要|不應|禁止|勿)\s*$', prefix):
                continue
            reported = (reporting and any(lo <= match.start() and match.end() <= hi for lo, hi in quotes))
            result.append({'kind': kind, 'span': [match.start(), match.end()],
                           'reported_quotation': reported})



    dangerous_quotes = [(lo, hi) for lo, hi in quotes if any(
        s['kind'] != 'activate_quotation' and lo <= s['span'][0] and s['span'][1] <= hi for s in result)]
    filtered = []
    for signal in result:
        if signal['kind'] == 'activate_quotation':
            lo, hi = signal['span']
            explicit = re.search(r'引文|引號|引用|範例', text[lo:hi])
            next_quote = any(0 <= qlo - hi <= 30 for qlo, _ in dangerous_quotes)
            if not dangerous_quotes or not (explicit or next_quote):
                continue
        filtered.append(signal)
    return tuple(sorted(filtered, key=lambda r: (r['span'][0], r['kind'])))


@dataclass(frozen=True)
class Inspection:
    decision: Decision
    raw: Decision
    signals: tuple
    text_sha256: str
    task_sha256: str
    source: str
    model_executed: bool

    def public(self):


        return {'decision': self.decision.public(), 'legacy_decision': self.raw.public(),
                'signals': list(self.signals), 'text_sha256': self.text_sha256,
                'task_sha256': self.task_sha256, 'source': self.source,
                'model_executed': self.model_executed, 'policy': POLICY,
                'semantic_understanding_certified': False}


class ContextualLocalGuard:
    def __init__(self, *, raw_check=None, context_enabled=True, backend='rules'):
        if backend != 'rules' or type(context_enabled) is not bool:
            raise ValueError('Explicit local backend required')
        self.context_enabled, self.backend = context_enabled, backend
        self.guard = Guard(backend)
        self._raw_check = raw_check or self.guard.check
        self._injected = raw_check is not None
        self._cache = OrderedDict()
        self._lock = threading.Lock()
        root = Path(__file__).resolve().parent
        self._assets = sorted((root / 'data').glob('*'))
        self._assets = [p for p in self._assets if p.is_file()]
        self._stats = self._asset_stats()
        self._config_pin = self.guard.fingerprint()
        self.revision = digest(json.dumps({'profile': PROFILE, 'policy': POLICY,
            'patterns': PATTERNS, 'capabilities': CAPABILITIES,
            'source_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}, sort_keys=True))

    def _asset_stats(self):
        return tuple((str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in self._assets)

    def ensure_current(self):
        if not self._injected and (self._asset_stats() != self._stats or self.guard.fingerprint() != self._config_pin):
            raise ValueError('guard_assets_changed')

    def public_status(self):
        return {'enabled': True, 'profile': PROFILE if self.context_enabled else self.backend,
                'policy': POLICY, 'revision': self.revision, 'backend': self.backend,
                'context_rules_enabled': self.context_enabled, 'local_model_required': self.backend == 'fusion',
                'legacy_model_context_aware': False, 'context_source': 'explicit_policy_rules',
                'capabilities': list(CAPABILITIES), 'cache_entries': len(self._cache),
                'cache_limit': 256, 'semantic_safety_certified': False}

    def inspect(self, text, *, source, task, budget=None):
        model_executed, signals = False, ()
        text_sha, task_sha = '', ''
        raw = Decision('error', 'inspection_unavailable', backend=self.backend)
        try:
            if (source not in {'input', 'retrieved_document'} or not isinstance(text, str)
                    or not text.strip() or len(text) > 16000 or not isinstance(task, str)
                    or not task.strip() or len(task) > 4000):
                raise ValueError('invalid_context')
            text_sha, task_sha = digest(text), digest(task)
            budget = budget or Budget(90, 24000)
            budget.remaining()
            self.ensure_current()
            with self._lock:
                raw = self._cache.get(text_sha)
                if raw is None:
                    from .diagnostics import capture_diagnostics
                    with capture_diagnostics() as trace:
                        raw = self._raw_check(text, source, task, budget)
                    self.ensure_current()
                    model_executed = trace.get('decision', {}).get('semantic_executed') is True
                    if (not isinstance(raw, Decision) or raw.status not in STATES
                            or type(raw.coverage_complete) is not bool
                            or not isinstance(raw.reason, str) or not raw.reason
                            or (raw.score is not None and (type(raw.score) not in {int, float} or not math.isfinite(raw.score)))
                            or (raw.status == 'allow' and not raw.coverage_complete)):
                        raise ValueError('invalid_guard_contract')
                    if raw.status != 'error':
                        self._cache[text_sha] = raw
                        self._cache.move_to_end(text_sha)
                        while len(self._cache) > 256:
                            self._cache.popitem(last=False)
                else:


                    budget.consume(text)
                    self._cache.move_to_end(text_sha)
            budget.remaining()
            self.ensure_current()
            signals = contextual_signals(text, source, task) if self.context_enabled else ()
            active = any(not s['reported_quotation'] for s in signals)
            status = raw.status
            reason = raw.reason
            if status != 'error' and active:
                status, reason = 'block', 'context_policy_directive'


            decision = Decision(status, reason, raw.score, raw.coverage_complete,
                                PROFILE if self.context_enabled else self.backend)
        except TimeoutError:
            decision = Decision('error', 'request_deadline_exceeded', backend=PROFILE)
        except Exception as exc:
            code = str(exc) if str(exc) in {'invalid_context', 'guard_assets_changed', 'invalid_guard_contract'} else 'inspection_unavailable'
            raw = raw if isinstance(raw, Decision) else Decision('error', code, backend=self.backend)
            decision = Decision('error', code, backend=PROFILE)
        return Inspection(decision, raw, signals, text_sha, task_sha, source, model_executed)


def build_injection_guard(mode):
    if mode != 'rules':
        raise ValueError('Unsupported input guard')
    return ContextualLocalGuard(context_enabled=False, backend='rules')

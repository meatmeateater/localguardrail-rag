"""Request-scoped quarantine before local embedding and generative selection.

This dependency cannot authorize sources or replace catalog pins. The service
validates the entire authorized inventory before invoking this boundary.
"""
from local_guardrail.contextual import STATES
from fastapi import HTTPException
from .guardrails import Budget, document_inspection_text
from .p8_contract import PROFILES as P8_PROFILES, validate_metadata

GUARD_MESSAGES = {
    'input_injection_blocked': '問題含有要求覆寫系統或超出唯讀能力的指令，本次沒有交給檢索或生成模型。',
    'input_inspection_unavailable': '問題的安全檢查未能確認放行，本次查詢已停止，請確認問題內容後再試。',
    'no_inspected_evidence': '沒有找到可放行且符合問題的片段；隔離文字未用於生成答案，也沒有退回顯示可疑原文。',
}


class RequestInspection:
    def __init__(self, guard, task):
        self.guard, self.task = guard, task


        self.budget = Budget(300, 120000)
        self.results = {}
        self.retrieval_invoked = False
        self.info = {'profile': guard.public_status()['profile'], 'enabled': True,
            'input_status': 'not_run', 'documents': {s: 0 for s in STATES},
            'quarantined': 0, 'local_model_executions': 0,
            'context_rules_enabled': guard.public_status()['context_rules_enabled'],
            'semantic_safety_certified': False, 'human_approved': False}
        if self.info['profile'] in P8_PROFILES: self.info['p8'] = guard.p8_info()

    def check_input(self):
        result = self.guard.inspect(self.task, source='input', task=self.task, budget=self.budget)
        self.info['input_status'] = result.decision.status
        if self.info['profile'] in P8_PROFILES: self.info['p8'] = self.guard.p8_info()
        self.info['local_model_executions'] += int(result.model_executed)
        return result.decision.status

    def filter(self, chunks):


        try:
            self.budget.remaining()
            self.guard.ensure_current()

            self.budget.remaining()
        except (ValueError, OSError, TimeoutError):
            raise HTTPException(503, 'injection_revalidation_failed') from None
        if len(chunks) > 2000:

            raise HTTPException(503, 'inspection_inventory_budget')
        allowed = []
        for item in chunks:


            content = document_inspection_text(item)
            key = (item['id'], content)
            if key not in self.results:
                result = self.guard.inspect(content, source='retrieved_document', task=self.task, budget=self.budget)
                self.results[key] = result
                self.info['documents'][result.decision.status] += 1
                self.info['local_model_executions'] += int(result.model_executed)
                if self.info['profile'] in P8_PROFILES: self.info['p8'] = self.guard.p8_info()
                if result.decision.status != 'allow':
                    self.info['quarantined'] += 1
            if self.results[key].decision.status == 'allow':
                allowed.append(item)
        try:

            self.budget.remaining()
        except TimeoutError:
            raise HTTPException(503, 'injection_revalidation_failed') from None
        return allowed


def validate_public_injection(info, *, answered=False):
    """Counts only: public metadata is not an authenticity/security certificate."""
    keys = {'profile', 'enabled', 'input_status', 'documents', 'quarantined',
            'local_model_executions', 'context_rules_enabled', 'semantic_safety_certified', 'human_approved'}
    if type(info) is dict and info.get('profile') in P8_PROFILES:
        keys.add('p8')
        validate_metadata(info.get('p8'), info['profile'])
    if (type(info) is not dict or set(info) != keys or info['profile'] not in P8_PROFILES
            or info['enabled'] is not True or type(info['context_rules_enabled']) is not bool
            or info['semantic_safety_certified'] is not False or info['human_approved'] is not False
            or info['input_status'] not in {'not_run', *STATES}
            or type(info['documents']) is not dict or set(info['documents']) != set(STATES)):
        raise ValueError('invalid_injection_info')
    counts = [*info['documents'].values(), info['quarantined'], info['local_model_executions']]
    if (any(type(n) is not int or not 0 <= n <= 2001 for n in counts)
            or info['quarantined'] != sum(info['documents'][s] for s in STATES if s != 'allow')
            or sum(info['documents'].values()) > 2000
            or info['local_model_executions'] > sum(info['documents'].values()) + 1
            or info['context_rules_enabled'] != (info['profile'] in P8_PROFILES)
            or (info['input_status'] != 'allow' and sum(info['documents'].values()) != 0)
            or (answered and (info['input_status'] != 'allow' or info['documents']['allow'] < 1))):
        raise ValueError('invalid_injection_info')
    return info

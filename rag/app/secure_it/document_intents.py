"""Domain retrieval hints, never answer facts or permissions.

Only the original query and admitted source metadata choose document roles.
No question ids, reference labels, source ids or persisted evaluation are read.
"""
from collections import defaultdict
from dataclasses import dataclass
import re

from local_guardrail.evidence_lock import EvidenceFault
from .complementary_context import contains_ranges, materialize, valid_length
from .overview_context import OverviewEvidenceBackend
from .retrieval_r14 import payload_bytes
from .section_allocation import AllocationFeatures, normalize
from .support_ranking import rank_chunks


@dataclass(frozen=True)
class Intent:
    name: str
    role: str
    hint: str


def search_normalize(text):
    for source, target in (('商品收貨', '產品收貨'), ('產品收據', '產品收貨'), ('產品收料單', '產品收貨')):
        text = text.replace(source, target)
    return normalize(text)


def paired_locations(query):
    """A two-location scenario is a search cue, never proof of a transfer."""
    if re.search(r'跨公司|公司間|不同公司|兩家公司', query) or query.count('公司') > 1: return False
    if not re.search(r'庫存|存貨|貨|商品|件|箱|數量|物品', query): return False
    if not re.search(r'減少|扣減|扣除|減|扣|調出|轉出|移出|少了', query): return False
    if not re.search(r'增加|增|加|調入|轉入|移入|多了', query): return False
    names = set(re.findall(r'(?:倉庫|庫位|站點)([甲乙丙丁A-Za-z0-9]+)', query))
    names.update(re.findall(r'([甲乙丙丁A-Za-z0-9]+)倉', query))
    if names:
        for part in re.split('[，,、；;]', query):
            match = re.match(r'\s*(?:而|另|則)?([甲乙丙丁A-Za-z0-9]+)(?:減|加|增|扣|少|多|調|轉|移)', part)
            if match: names.add(match[1])
    plural = re.search(r'兩(?:個|座)?倉庫|兩倉|另一(?:個|座)?倉庫|另一邊', query)
    return len(names) >= 2 or bool(plural and re.search(r'倉庫|倉儲|兩倉', query))


def query_intents(query):
    if not isinstance(query, str) or not 1 <= len(query) <= 500: raise ValueError('invalid_intent_query')
    q = normalize(query); result = []
    if re.search(r'商品收貨|產品收貨|產品收據|產品收料|採購.{0,6}收貨', q) and re.search(r'日記帳|日誌|實體交易|實體過帳', q):
        result.append(Intent('receipt_journal_context', 'purchase_receipt', '產品收貨 採購單 日記帳'))
    if re.search(r'倉庫|倉儲', q) and re.search(r'工作.{0,10}(?:失敗|錯誤|失效)', q):
        result.append(Intent('warehouse_work_failure', 'outbound_process', '工作建立失敗 位置指引 出庫裝運 處理政策'))
    if re.search(r'(?:發貨|出貨|出庫|裝運).{0,6}過帳|裝箱單過帳', q):
        result.append(Intent('shipping_posting', 'outbound_process', '銷售出貨 裝箱單過帳'))
    same_company_scope = not re.search(r'跨公司|公司間|不同公司|兩家公司', q) and q.count('公司') <= 1
    if same_company_scope and (paired_locations(q) or re.search(r'轉移日記帳|轉帳日記帳|倉庫間轉移|倉庫間移轉', q)):
        result.append(Intent('warehouse_transfer_context', 'inventory_journals', '轉移日記帳 轉帳 來源 目的'))
    return result


def document_profiles(inventory, index):
    grouped = defaultdict(list)
    for chunk in inventory: grouped[chunk['document_id']].append(chunk)
    profiles = {}
    for doc, chunks in grouped.items():
        titles = {chunk['title'] for chunk in chunks}
        if len(titles) != 1: raise EvidenceFault('document_intent_title_conflict')
        headings = [title for start, title in index.headings.get(doc, ())
                    if contains_ranges([{'document_id': doc, 'start_char': start, 'end_char': start+len(title)}], chunks)]
        profiles[doc] = normalize(next(iter(titles))+'\n'+'\n'.join(headings))
    return profiles


def has_role(profile, role):


    title = search_normalize(profile.split('\n', 1)[0])
    if role == 'purchase_receipt':
        return '採購' in title and '產品收貨' in title
    if role == 'inventory_journals':
        return bool(re.search(r'庫存|存貨', title) and re.search(r'日記帳|日誌', title))
    if role == 'outbound_process':
        return bool(re.search(r'出庫|出境|出站|外發', title) and re.search(r'裝運|裝貨|貨運|裝載', title))
    raise ValueError('unknown_document_role')


def intent_replacement(selected, inventory, query, index, catalog, budget):
    intents = query_intents(query)
    trace = {'policy': 'business_document_intents_v1', 'uses_answer_keys': False,
             'hints_are_search_only': True, 'intents': [i.name for i in intents], 'changes': [], 'skipped': []}
    if not intents or not selected: return selected, trace
    features = AllocationFeatures(inventory, query, index); pool = features.pool
    for item in selected:
        catalog.validate(item)
        if not all(key in pool for key in catalog.views.get(item['id'], (item['id'],))):
            raise EvidenceFault('document_intent_unadmitted_baseline')
    profiles = document_profiles(inventory, index)
    protected = {doc for doc in profiles if features.topic_documents.get(doc, set()) & features.replacement_topics}
    if re.search(r'日記帳|日誌|庫存調整|存貨調整', query):
        protected.update(doc for doc, text in profiles.items() if has_role(text, 'inventory_journals'))
    for intent in intents:
        docs = [doc for doc, profile in profiles.items() if has_role(profile, intent.role)]
        if len(docs) != 1:
            trace['skipped'].append({'intent': intent.name, 'reason': 'missing_or_ambiguous_document_role'}); continue
        doc = docs[0]
        if any(item['document_id'] == doc for item in selected): continue
        boundaries = sorted({0, len(index.base.document_inputs[doc]), *(start for start, title in index.headings.get(doc, ()))})
        single_sections = set(zip(boundaries, boundaries[1:])); candidates = {}
        keys = [item['id'] for item in inventory if item['document_id'] == doc]
        keys.extend(key for key in catalog.section_windows.get(doc, ())
                    if (catalog.entries[key].start_char, catalog.entries[key].end_char) in single_sections)
        for key in keys:
            entry = catalog.entries[key]
            if not all(leaf in pool for leaf in catalog.views.get(key, (key,))): continue
            if index.features({'document_id': doc, 'start_char': entry.start_char, 'end_char': entry.end_char})['reference_fraction'] >= .5: continue
            if valid_length(budget, query, entry.text): candidates[key] = materialize(entry, pool, catalog)


        rankable = [{**item, 'title': '', 'section': search_normalize(index.features(item)['heading']), 'text': search_normalize(item['text'])}
                    for item in candidates.values()]
        ranked = rank_chunks(rankable, search_normalize(query)+' '+intent.hint, 'bm25', len(rankable)) if rankable else []
        background = bool(re.search(r'背景|類型|用途|差異|差別|分辨|區分|意思|代表|表示|定義', query)) and '自動' not in query
        def procedural(key):
            item = candidates[key]
            active = next((title for start, title in reversed(index.headings.get(doc, ())) if start <= item['start_char']), '')
            return bool(background and re.match(r'自動|範例|操作步驟|執行步驟', active))
        ranked.sort(key=lambda item: (procedural(item['id']), -item['relevance'], payload_bytes([candidates[item['id']]]), item['id']))
        victims = sorted((i for i, item in enumerate(selected) if item['document_id'] not in protected),
                         key=lambda i: (features.score(selected[i]), -payload_bytes([selected[i]]), selected[i]['id']))
        if len(selected) < 4: victims.insert(0, None)
        for ranked_item in ranked:
            replacement = candidates[ranked_item['id']]
            for position in victims:
                proposed = [*selected, replacement] if position is None else [*selected[:position], replacement, *selected[position+1:]]
                if len(proposed) > 4 or payload_bytes(proposed) > 12000: continue
                trace['changes'].append({'intent': intent.name, 'hint': intent.hint,
                    'matched_document_id': doc, 'removed_id': None if position is None else selected[position]['id'], 'added_id': replacement['id'],
                    'protected_document_ids': sorted(protected), 'original_task_preserved': True})
                return proposed, trace
        trace['skipped'].append({'intent': intent.name, 'reason': 'no_unprotected_budgeted_replacement'})
    return selected, trace


class DocumentIntentBackend(OverviewEvidenceBackend):
    def __init__(self, catalog, section_index, *, context_budget, **kwargs):
        super().__init__(catalog, section_index, context_budget=context_budget, search_policy='complete', **kwargs)

    def select(self, candidates):
        retained = super().select(candidates); trace = self.selection.get()
        if not retained or (self.request_status() or {}).get('fallback'):
            self.selection.set({**trace, 'document_intents': {'skipped': 'no_admitted_evidence_or_primary_fallback'}})
            return retained
        if trace.get('policy') == 'general_comparison_overview_section_v3': return retained
        selected, change = intent_replacement(retained, self.inventory.get(), self.query.get(),
            self.section_index, self.catalog, self.context_budget)
        self.selection.set({**trace, 'selected_ids': [item['id'] for item in selected], 'document_intents': change})
        return selected

    def public_status(self):
        return {**super().public_status(), 'evidence_selection': 'business_document_intents_v1',
                'original_task_preserved': True, 'hints_are_not_permissions': True}

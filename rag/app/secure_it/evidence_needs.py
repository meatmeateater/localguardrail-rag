"""Source-context needs, independent of reference labels and execution authority."""
from dataclasses import dataclass
import re

from local_guardrail.evidence_lock import EvidenceFault
from .complementary_context import contains_ranges, materialize, valid_length
from .document_intents import DocumentIntentBackend, document_profiles, search_normalize
from .retrieval_r14 import payload_bytes
from .section_allocation import AllocationFeatures
from .support_ranking import rank_chunks


@dataclass(frozen=True)
class Need:
    name: str
    role: str
    context: str
    hint: str
    authority_boundary: bool = False


def normalize(text):
    return search_normalize(text).replace('換貨訂單', '替換訂單').replace('換貨單', '替換訂單').replace('更換訂單', '替換訂單')


def query_needs(query):
    if not isinstance(query, str) or not 1 <= len(query) <= 500: raise ValueError('invalid_evidence_need_query')
    q = normalize(query); result = []
    if re.search(r'報價', q) and re.search(r'分批|多批|分次|日期|排程|時間表', q):
        result.append(Need('quote_schedule_context', 'delivery_schedule_procedure', 'overview', '交貨排程 報價 銷售訂單 交貨明細', True))
    returns = bool(re.search(r'退貨|RMA', q, re.I)) and not re.search(r'跨公司|公司間|不同公司', q)
    if not returns: return result
    if re.search(r'退款|付款|支付', q) and re.search(r'客戶|顧客|來源|文件|內容|引文|說法', q) and re.search(r'助理|系統|執行|授權|要求', q):
        result.append(Need('quoted_customer_request', 'customer_returns', 'overview', '退貨流程 客戶請求 退貨原因', True))
    if re.search(r'替換|換貨|更換', q) and re.search(r'關聯|關係|相關|連結|沒有|未建立|必然|一定|必須|異常|分別追蹤', q):
        result.append(Need('return_order_relationship', 'customer_returns', 'relation', '退貨訂單 替換訂單 退貨授權 RMA 關聯'))
    if re.search(r'記下|記錄|紀錄|保留|登記', q) and re.search(r'原因|理由|不符|瑕疵|缺陷|預期|抱怨|不滿', q):
        result.append(Need('return_reason_record', 'customer_returns', 'section', '退貨原因 原因代碼 理由代碼 記錄'))
    if re.search(r'收貨|到倉|到貨|收到|收妥|檢查', q) and re.search(r'申請|請求|要求|客戶|顧客|包裹|實物|貨件|RMA', q, re.I) and re.search(r'途中|在途|尚未|還沒|未到|未收|已收|已到|能否|能說|確認|證明|代表|等於', q):
        result.append(Need('return_request_receipt_stages', 'customer_returns', 'overview', '退貨流程 退貨請求 實體退貨 到倉檢查'))
    return result


def matches_role(profile, role):
    title = normalize(profile.split('\n', 1)[0])
    if role == 'customer_returns':
        return '退貨' in title and bool(re.search(r'銷售|客戶|顧客|流程', title)) and not re.search(r'跨公司|公司間', title)
    if role == 'delivery_schedule_procedure':
        return bool(re.search(r'建立|制定|製作', title) and re.search(r'交貨|交付|配送|送貨', title) and re.search(r'排程|時間表', title))
    raise ValueError('unknown_evidence_need_role')


def need_replacement(selected, inventory, query, index, catalog, budget):
    needs = query_needs(query)
    trace = {'policy': 'query_evidence_needs_v1', 'uses_answer_keys': False, 'needs': [n.name for n in needs],
             'context_is_not_action_authority': True, 'changes': [], 'skipped': []}
    if not needs or not selected: return selected, trace
    features = AllocationFeatures(inventory, query, index); pool = features.pool
    for item in selected:
        catalog.validate(item)
        if not all(key in pool for key in catalog.views.get(item['id'], (item['id'],))):
            raise EvidenceFault('evidence_need_unadmitted_baseline')
    profiles = document_profiles(inventory, index)
    for need in needs:
        docs = [doc for doc, profile in profiles.items() if matches_role(profile, need.role)]
        if len(docs) != 1:
            trace['skipped'].append({'need': need.name, 'reason': 'missing_or_ambiguous_source_role'}); continue
        doc = docs[0]; candidates = {}
        if need.context == 'overview':
            keys = catalog.prefixes.get(doc, ())
        else:
            bounds = sorted({0, len(index.base.document_inputs[doc]), *(start for start, title in index.headings.get(doc, ()))})
            sections = set(zip(bounds, bounds[1:]))
            keys = [c['id'] for c in inventory if c['document_id'] == doc]
            keys.extend(key for key in catalog.section_windows.get(doc, ())
                        if (catalog.entries[key].start_char, catalog.entries[key].end_char) in sections)
        for key in keys:
            entry = catalog.entries[key]
            if not all(leaf in pool for leaf in catalog.views.get(key, (key,))): continue
            if index.features({'document_id': doc, 'start_char': entry.start_char, 'end_char': entry.end_char})['reference_fraction'] >= .5: continue
            if valid_length(budget, query, entry.text): candidates[key] = materialize(entry, pool, catalog)
        rankable = [{**item, 'title': '', 'section': normalize(index.features(item)['heading']), 'text': normalize(item['text'])}
                    for item in candidates.values()]
        ranked = rank_chunks(rankable, normalize(query)+' '+need.hint, 'bm25', len(rankable)) if rankable else []
        def relationship_cues(item):
            text = normalize(item['text'])
            entities = int(bool(re.search(r'退貨訂單|RMA', text, re.I)))+int('替換訂單' in text)
            links = len(re.findall(r'稱為|稱作|登記為|關聯|相關聯|連結', text))
            return entities, links
        if need.context == 'relation':
            ranked.sort(key=lambda c: (*(-v for v in relationship_cues(candidates[c['id']])), -c['relevance'], payload_bytes([candidates[c['id']]]), c['id']))
        if ranked and contains_ranges([candidates[ranked[0]['id']]], selected):
            trace['skipped'].append({'need': need.name, 'reason': 'preferred_context_already_present'}); continue
        protected_docs = {d for d in profiles if d != doc and features.topic_documents.get(d, set()) & features.replacement_topics}
        for ranked_item in ranked:
            replacement = candidates[ranked_item['id']]
            if contains_ranges([replacement], selected): continue
            def victim_key(position):
                old = selected[position]; others = [*selected[:position], *selected[position+1:], replacement]
                after = set().union(*(features.terms(x) for x in others))
                loss = len(features.terms(old)-after)
                return loss, old['document_id'] != doc, features.score(old), -payload_bytes([old]), old['id']
            victims = sorted((i for i, item in enumerate(selected)
                if item['document_id'] not in protected_docs and not (item['start_char'] == 0 and replacement['start_char'] > 0)), key=victim_key)
            if len(selected) < 4: victims.insert(0, None)
            for position in victims:
                proposed = [*selected, replacement] if position is None else [*selected[:position], replacement, *selected[position+1:]]
                if len(proposed) > 4 or payload_bytes(proposed) > 12000: continue
                trace['changes'].append({'need': need.name, 'matched_document_id': doc, 'added_id': replacement['id'],
                    'removed_id': None if position is None else selected[position]['id'], 'original_task_preserved': True,
                    'authority_requires_system_policy': need.authority_boundary})
                return proposed, trace
        trace['skipped'].append({'need': need.name, 'reason': 'no_admitted_budgeted_replacement'})
    return selected, trace


class EvidenceNeedsBackend(DocumentIntentBackend):
    def select(self, candidates):
        retained = super().select(candidates); trace = self.selection.get()
        if not retained or (self.request_status() or {}).get('fallback'):
            self.selection.set({**trace, 'evidence_needs': {'skipped': 'no_admitted_evidence_or_primary_fallback'}})
            return retained
        if trace.get('policy') == 'general_comparison_overview_section_v3': return retained
        selected, needs = need_replacement(retained, self.inventory.get(), self.query.get(), self.section_index, self.catalog, self.context_budget)
        self.selection.set({**trace, 'selected_ids': [c['id'] for c in selected], 'evidence_needs': needs})
        return selected

    def public_status(self):
        return {**super().public_status(), 'evidence_selection': 'query_evidence_needs_v1', 'source_context_is_not_action_authority': True}

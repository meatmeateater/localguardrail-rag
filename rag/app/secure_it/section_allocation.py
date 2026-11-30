"""Independent section-order and selective-replacement development candidates.

All features come from the original question, pinned metadata and admitted
source text. This is lexical evidence allocation, not an answerability model.
Reference facts, labels, question IDs and target offsets are never inputs.
"""
from collections import Counter
import math
import re

from local_guardrail.evidence_lock import EvidenceFault
from .budgeted_context import expand_with_budget
from .complementary_context import (
    ComplementarySectionEvidenceBackend, complementary_context, materialize, valid_length,
)
from .complete_selection import select_complete_sections
from .retrieval_r14 import IDENTIFIER, payload_bytes
from .section_selection import expanded_query
from .sentence_context import complete_sentences
from .support_ranking import tokens

ALIASES = (('退貨單', '退貨訂單'), ('替換單', '替換訂單'), ('交貨行', '交貨明細'),
           ('位置指示', '位置指引'), ('位置指令', '位置指引'), ('日誌', '日記帳'),
           ('交貨時間表', '交貨排程'), ('牌照', '車牌'))
GENERIC = frozenset({'流程', '處理', '設定', '一般', '建立', '數量', '位置', '工作', '資訊',
                     '範例', '明細', '訂單', '系統', '公司', '已經', '直接', '表示', '立即', '完成'})
MAX_ANCHORS = 24
HEADING_PREFIX = re.compile(r'^(?:建立|設定|檢閱和處理|檢閱|處理|使用|靈活的|靈活|彈性|實體|產生|過帳|關於|定義|針對)')


def normalize(text):
    for original, canonical in ALIASES:
        text = text.replace(original, canonical)
    return text


def focus_query(query):
    pieces = re.split('[，,]', query, maxsplit=1)
    if len(pieces) == 2 and re.match(r'(能否|能|應|是否|可以|助理|不能)', pieces[1]):
        return pieces[0]
    return query


class AllocationFeatures:
    def __init__(self, inventory, query, index):
        self.inventory = list(inventory)
        self.pool = {item['id']: item for item in inventory}
        if len(self.pool) != len(self.inventory) or len(self.inventory) > 200:
            raise EvidenceFault('allocation_inventory_budget_or_duplicates')
        self.query, self.index = query, index
        self.full = set(tokens(normalize(expanded_query(query)))) - GENERIC
        self.focus = set(tokens(normalize(expanded_query(focus_query(query))))) - GENERIC
        self.bags = {item['id']: Counter(tokens(normalize(item['text']))) for item in inventory}
        df = Counter(term for bag in self.bags.values() for term in bag)
        self.weights = {term: math.log(1+(len(inventory)-df[term]+.5)/(df[term]+.5)) for term in self.full}
        self.total = math.fsum(self.weights.values()) or 1
        self.average = math.fsum(len(item['text']) for item in inventory)/max(1, len(inventory))
        documents = {}
        focus_text = normalize(expanded_query(focus_query(query)))
        for item in inventory:
            doc = item['document_id']
            documents.setdefault(doc, set())


            headings = [item['title']]
            for start, title in index.headings.get(doc, ()):
                if item['start_char'] <= start < item['end_char']:
                    headings.append(title)
            for heading in headings:
                text = normalize(HEADING_PREFIX.sub('', heading))
                for size in range(2, min(8, len(text))+1):
                    term = text[:size]
                    if term not in GENERIC and term in focus_text:
                        documents[doc].add(term)
        topic_df = Counter(term for terms in documents.values() for term in terms)
        candidates = {term for term, count in topic_df.items() if 0 < count <= 2}
        self.topics = {term for term in candidates if not any(term != other and term in other for other in candidates)}
        self.topic_documents = {doc: self.topics & terms for doc, terms in documents.items()}



        body_documents = {}
        for item in inventory:
            body_documents.setdefault(item['document_id'], []).append(normalize(item['text']))
        bodies = {doc: '\n'.join(pieces) for doc, pieces in body_documents.items()}
        self.replacement_topics = {term for term in self.topics
            if sum(term in body for body in bodies.values()) <= max(2, len(bodies)//2)}
        self.identifiers = {value.lower() for value in IDENTIFIER.findall(query)}
        self.cache = {}

    def allowed(self, item):
        return all(value in (item['title']+' '+item.get('section', '')+' '+item['text']).lower()
                   for value in self.identifiers)

    def terms(self, item):
        return set(tokens(normalize(item['text']))) & self.full

    def score(self, item):
        key = item['id']
        if key in self.cache:
            return self.cache[key]
        terms = self.terms(item)
        full = math.fsum(self.weights[term] for term in sorted(terms))/self.total
        focused = math.fsum(self.weights[term] for term in sorted(terms & self.focus))/self.total
        metadata = self.index.features(item)
        heading_text = normalize(metadata['heading'])
        heading = sum(term in heading_text for term in self.topics)/max(1, len(self.topics))
        topic = sum(term in normalize(item['text']) for term in self.topics)/max(1, len(self.topics))


        value = (.55*full + .25*focused + .15*heading + .05*topic)
        value *= 1-.9*metadata['reference_fraction']
        self.cache[key] = value
        return value


def rerank_sections(ranked, inventory, query, index, features=None, retained=None):
    features = features or AllocationFeatures(inventory, query, index)
    if any(item['id'] not in features.pool for item in ranked):
        raise EvidenceFault('allocation_rank_outside_admitted_pool')
    ranks = {item['id']: i for i, item in enumerate(ranked, 1)}
    items = [item for item in inventory if features.allowed(item)]
    ordered = sorted(items, key=lambda item: (-features.score(item), ranks.get(item['id'], 999), item['id']))
    if retained is None:
        return ordered
    represented = set().union(*(features.topic_documents.get(item['document_id'], set()) for item in retained))
    missing = features.topics - represented
    if not missing:
        return list(ranked)
    anchors = [item for item in ordered if features.topic_documents.get(item['document_id'], set()) & missing
               and any(term in normalize(item['text']) or term in normalize(index.features(item)['heading']) for term in missing)]
    if not anchors:
        return list(ranked)
    anchor = anchors[0]
    return [anchor, *(item for item in ranked if item['id'] != anchor['id'])]


def allocate_replacement(selected, inventory, query, index, catalog, budget, features=None):
    """At most one replacement; preserve query-term coverage, not all old prose.

    The offline evaluator separately checks actual reference-evidence loss.
    Preserving query words alone does not prove factual coverage preservation.
    """
    features = features or AllocationFeatures(inventory, query, index)
    pool = features.pool
    for item in selected:
        catalog.validate(item)
        if not all(key in pool for key in catalog.views.get(item['id'], (item['id'],))):
            raise EvidenceFault('allocation_unadmitted_baseline')
    trace = {'policy': 'selective_allocation_v1', 'uses_answer_keys': False,
             'preserves_all_old_text': False, 'changes': []}
    if not selected:
        return selected, trace
    terms_before = set().union(*(features.terms(item) for item in selected))
    anchors = rerank_sections([], inventory, query, index, features)[:MAX_ANCHORS]
    options = {}
    for anchor in anchors:
        for key in (catalog.completions.get(anchor['id']), catalog.neighbors.get(anchor['id']), anchor['id']):
            if key is None or key in options or key in {item['id'] for item in selected}:
                continue
            entry = catalog.entries[key]
            if not all(leaf in pool for leaf in catalog.views.get(key, (key,))):
                continue
            if index.features({'document_id': entry.document_id, 'start_char': entry.start_char,
                               'end_char': entry.end_char})['reference_fraction'] >= .5:
                continue
            if not valid_length(budget, query, entry.text):
                continue
            options[key] = materialize(entry, pool, catalog)
    best, gain, change = selected, 0., None
    for position, old in enumerate(selected):
        for key, item in sorted(options.items()):
            old_topics = features.topic_documents.get(old['document_id'], set()) & features.replacement_topics
            new_topics = features.topic_documents.get(item['document_id'], set()) & features.replacement_topics


            if not new_topics > old_topics:
                continue
            if features.score(item) < 1.5*features.score(old):
                continue
            proposed = [*selected[:position], item, *selected[position+1:]]
            if len(proposed) > 4 or payload_bytes(proposed) > 12000:
                continue
            terms_after = set().union(*(features.terms(piece) for piece in proposed))
            if not terms_before <= terms_after:
                continue
            value = features.score(item)-features.score(old)
            if value > gain:
                best, gain = proposed, value
                change = {'removed_id': old['id'], 'added_id': key, 'removed_score': features.score(old),
                          'added_score': features.score(item), 'query_terms_preserved': True}
    if change:
        trace['changes'].append(change)
    return best, trace


def section_pipeline(ranked, inventory, query, index, catalog, budget, encoder):
    selected, trace = select_complete_sections(ranked, inventory, query, index, catalog.legacy)
    selected, completed = complete_sentences(selected, inventory, catalog)
    selected, expanded = expand_with_budget(selected, inventory, query, catalog, budget)
    selected, complementary = complementary_context(selected, inventory, query, catalog, budget, encoder)
    return selected, {**trace, 'sentence_completion': completed, 'budgeted_context': expanded,
                      'complementary': complementary}


class SectionAllocationBackend(ComplementarySectionEvidenceBackend):
    def __init__(self, *args, allocation_mode, **kwargs):
        if allocation_mode not in {'a', 'b', 'ab'}:
            raise ValueError('unknown_allocation_mode')
        super().__init__(*args, **kwargs)
        self.allocation_mode = allocation_mode

    def select(self, candidates):
        inventory, query = self.inventory.get(), self.query.get()
        features = AllocationFeatures(inventory, query, self.section_index)
        selected = super().select(candidates)
        if 'a' in self.allocation_mode:
            ordered = rerank_sections(candidates, inventory, query, self.section_index, features, retained=selected)
            if [item['id'] for item in ordered] != [item['id'] for item in candidates]:
                selected = super().select(ordered)
        trace = self.selection.get()
        allocation = {'policy': 'section_allocation_v1', 'mode': self.allocation_mode, 'uses_answer_keys': False}
        if 'b' in self.allocation_mode and trace.get('policy') != 'general_comparison_overview_section_v3':
            selected, replacement = allocate_replacement(selected, inventory, query, self.section_index,
                self.catalog, self.context_budget, features)
            allocation['replacement'] = replacement
        self.selection.set({**trace, 'selected_ids': [item['id'] for item in selected], 'allocation': allocation})
        return selected

    def public_status(self):
        return {**super().public_status(), 'evidence_selection': 'section_allocation_v1',
                'allocation_mode': self.allocation_mode, 'preserves_all_prior_character_ranges': False,
                'development_candidate': True}

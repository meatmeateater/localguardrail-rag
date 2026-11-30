"""Consolidate overlapping evidence, then spend free slots on complementary recall.

The complete old character ranges remain represented. Both candidate ranking
and token counting see only the SQL/guard-admitted pool, never answer keys.
"""
import copy
from dataclasses import asdict
import hashlib
import math

from local_guardrail.evidence_lock import EvidenceFault
from .budgeted_context import BudgetedSectionEvidenceBackend, MAX_COMBINATIONS, merged_ranges
from .hybrid_retrieval import EmbeddingUnavailable, check_vector, passage
from .retrieval_r14 import IDENTIFIER, payload_bytes
from .support_documents import source_bindings
from .support_ranking import rank_chunks


def materialize(entry, pool, catalog):
    ids = catalog.views.get(entry.id, (entry.id,))
    if not all(key in pool for key in ids):
        raise EvidenceFault('complement_unadmitted_source')
    if entry.id not in catalog.views:
        item = copy.deepcopy(pool[entry.id])
    else:
        leaves = [copy.deepcopy(pool[key]) for key in ids]
        item = {**copy.deepcopy(leaves[0]), **asdict(entry),
                '_source_items': leaves, '_source_bindings': source_bindings(leaves),
                'chunk_sha256': hashlib.sha256(entry.text.encode()).hexdigest()}
    catalog.validate(item)
    return item


def valid_length(budget, query, text):
    count = budget.count(query, text)
    if type(count) is not int or count <= 0:
        raise EvidenceFault('invalid_context_token_count')
    return count <= budget.max_tokens


def consolidate(selected, inventory, query, catalog, budget):
    """Bounded set cover of complete old views, with deterministic tie breaking."""
    pool = {item['id']: item for item in inventory}
    if len(pool) != len(inventory):
        raise EvidenceFault('complement_duplicate_inventory')
    if len(selected) > 4 or payload_bytes(selected) > 12000:
        raise EvidenceFault('complement_invalid_baseline_budget')
    for item in selected:
        catalog.validate(item)
        if not all(key in pool for key in catalog.views.get(item['id'], (item['id'],))):
            raise EvidenceFault('complement_unadmitted_baseline')
        if not valid_length(budget, query, item['text']):
            raise EvidenceFault('complement_baseline_exceeds_token_budget')
    if not selected:
        return [], {'merged': False, 'states': 0}
    full = (1 << len(selected)) - 1
    menu = {}
    for entry in catalog.entries.values():
        mask = sum(1 << i for i, old in enumerate(selected)
                   if entry.document_id == old['document_id']
                   and entry.start_char <= old['start_char'] and entry.end_char >= old['end_char'])
        if not mask or not all(key in pool for key in catalog.views.get(entry.id, (entry.id,))):
            continue

        if mask.bit_count() < 2 and entry.id not in {item['id'] for item in selected}:
            continue
        if valid_length(budget, query, entry.text):
            menu[entry.id] = (mask, materialize(entry, pool, catalog))
    best, states = list(selected), 0

    def objective(items):
        return len(items), payload_bytes(items), tuple(sorted(item['id'] for item in items))

    def search(keys, covered):
        nonlocal best, states
        states += 1
        if states > MAX_COMBINATIONS:
            return
        if covered == full:
            items = [menu[key][1] for key in keys]
            if payload_bytes(items) <= 12000 and objective(items) < objective(best):
                best = items
            return
        if len(keys) >= len(best):
            return
        first = next(i for i in range(len(selected)) if not covered & (1 << i))
        for key in sorted(menu):
            mask, item = menu[key]
            if mask & (1 << first) and key not in keys:
                search((*keys, key), covered | mask)

    search((), 0)
    if states > MAX_COMBINATIONS:
        return list(selected), {'merged': False, 'states': states, 'fallback': 'state_budget'}
    return best, {'merged': len(best) < len(selected), 'states': states,
                  'before_ids': [x['id'] for x in selected], 'after_ids': [x['id'] for x in best]}


def contains_ranges(before, after):
    old, new = merged_ranges(before), merged_ranges(after)
    return all(any(a <= start and b >= end for a, b in new.get(doc, []))
               for doc, spans in old.items() for start, end in spans)


def complementary_context(selected, inventory, query, catalog, budget, encoder):
    result, compact = consolidate(selected, inventory, query, catalog, budget)
    trace = {'policy': 'complementary_context_v1', 'consolidation': compact,
             'uses_answer_keys': False, 'added_ids': [], 'all_old_characters_preserved': True}
    if not selected or len(result) >= 4:
        return result, trace
    ranges = merged_ranges(result)
    identifiers = {value.lower() for value in IDENTIFIER.findall(query)}
    candidates = [item for item in inventory
                  if all(value in (item['title']+' '+item.get('section', '')+' '+item['text']).lower()
                         for value in identifiers)
                  and not any(start <= item['start_char'] and end >= item['end_char']
                              for start, end in ranges.get(item['document_id'], []))]
    if not candidates:
        return result, trace
    if encoder is None:
        return selected, {**trace, 'fallback': 'embedding_unavailable'}
    if len(candidates) > 200:
        raise EvidenceFault('complement_candidate_budget')
    lexical = rank_chunks([{**item, 'title': '', 'section': ''} for item in candidates], query, 'bm25', len(candidates))
    if not lexical:
        return result, trace
    lexical_rank = {item['id']: i for i, item in enumerate(lexical, 1)}


    vectors = encoder.encode([passage(item) for item in candidates])
    if len(vectors) != len(candidates):
        raise EvidenceFault('complement_embedding_inventory_changed')
    query_vector = check_vector(encoder.encode(['query: '+query])[0])
    scores = {item['id']: math.fsum(a*b for a, b in zip(query_vector, check_vector(vector), strict=True))
              for item, vector in zip(candidates, vectors, strict=True)}
    dense = sorted(candidates, key=lambda item: (-scores[item['id']], item['id']))
    dense_rank = {item['id']: i for i, item in enumerate(dense, 1)}
    ordered = sorted((item for item in candidates if item['id'] in lexical_rank and scores[item['id']] >= .85),
                     key=lambda item: (-(1/(20+lexical_rank[item['id']])+1/(20+dense_rank[item['id']])), item['id']))
    pool = {item['id']: item for item in inventory}
    for candidate in ordered:
        if len(result) >= 4:
            break
        if contains_ranges([candidate], result):
            continue


        keys = [catalog.completions.get(candidate['id']), candidate['id']]
        for key in keys:
            if not key:
                continue
            entry = catalog.entries[key]
            if not all(leaf in pool for leaf in catalog.views.get(key, (key,))):
                continue
            if not valid_length(budget, query, entry.text):
                continue
            item = materialize(entry, pool, catalog)
            if payload_bytes([*result, item]) > 12000:
                continue
            result.append(item)
            trace['added_ids'].append({'id': key, 'anchor_id': candidate['id'],
                                      'body_lexical_rank': lexical_rank[candidate['id']],
                                      'dense_rank': dense_rank[candidate['id']], 'cosine': scores[candidate['id']]})
            break
    if not contains_ranges(selected, result):
        raise EvidenceFault('complement_lost_original_characters')
    if len(result) > 4 or payload_bytes(result) > 12000:
        raise EvidenceFault('complement_final_budget_changed')
    return result, trace


class ComplementarySectionEvidenceBackend(BudgetedSectionEvidenceBackend):
    def select(self, candidates):
        selected = super().select(candidates)
        trace = self.selection.get()
        if (self.request_status() or {}).get('fallback'):
            result, complementary = selected, {'policy': 'complementary_context_v1',
                'fallback': 'primary_retrieval_failed', 'uses_answer_keys': False}
        else:
            try:
                result, complementary = complementary_context(selected, self.inventory.get(), self.query.get(),
                    self.catalog, self.context_budget, self.hybrid.encoder if self.hybrid else None)
            except EmbeddingUnavailable:
                result, complementary = selected, {'policy': 'complementary_context_v1',
                    'fallback': 'complement_embedding_failed', 'uses_answer_keys': False}
        self.selection.set({**trace, 'selected_ids': [item['id'] for item in result], 'complementary': complementary})
        return result

    def public_status(self):
        return {**super().public_status(), 'evidence_selection': 'complementary_sections_v1',
                'preserves_all_prior_character_ranges': True}

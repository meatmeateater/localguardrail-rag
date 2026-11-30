"""Coverage-preserving repacking of already-admitted neighbour windows.

Every leaf selected by the retained section policy must remain represented.
Overlapping windows may be repositioned to include additional adjacent context
within the same four slots / 12 KB budget. Reference answers are never inputs.
"""
from collections import Counter, defaultdict
from itertools import product
import math

from local_guardrail.evidence_lock import EvidenceFault
from .context_evidence import pack_neighbors
from .retrieval_r14 import payload_bytes
from .section_selection import SectionEvidenceBackend, expanded_query, select_sections
from .support_ranking import tokens

MAX_STATES = 4096


def leaf_ids(item, catalog):
    return frozenset(catalog.views.get(item['id'], (item['id'],)))


def select_complete_sections(ranked, inventory, query, index, catalog):
    if not ranked:
        return [], {'policy': 'complete_sections_v1', 'selected_ids': [], 'uses_answer_keys': False}
    baseline, old_trace = select_sections(ranked, inventory, query, index, catalog)
    if not baseline or old_trace.get('policy') == 'general_comparison_overview_section_v3':
        return baseline, old_trace
    pool = {x['id']: x for x in inventory}
    if len(pool) != len(inventory):
        raise EvidenceFault('complete_selection_duplicate_inventory')
    required = frozenset(k for x in baseline for k in leaf_ids(x, catalog))
    if not required.issubset(pool):
        raise EvidenceFault('complete_selection_unadmitted_baseline')


    menus, original = defaultdict(dict), defaultdict(list)
    for item in baseline:
        menus[item['document_id']][item['id']] = item
        original[item['document_id']].append(item)
    for item in inventory:
        doc = item['document_id']
        if doc not in original:
            continue
        views, _ = pack_neighbors([item], inventory, catalog)
        for view in views:
            if leaf_ids(view, catalog) & required and index.features(view)['reference_fraction'] < .5:
                menus[doc][view['id']] = view

    alternatives = []
    states = 0
    for doc, existing in original.items():
        need = frozenset(k for x in existing for k in leaf_ids(x, catalog))
        menu = menus[doc]
        leaves = {key: leaf_ids(item, catalog) for key, item in menu.items()}
        found = {tuple(sorted(x['id'] for x in existing)): existing}

        def search(chosen, covered):
            nonlocal states
            states += 1
            if states > MAX_STATES:
                return
            missing = need - covered
            if not missing:
                found[tuple(sorted(chosen))] = [menu[key] for key in chosen]


                if len(chosen) < len(existing):
                    for key in sorted(menu):
                        if key not in chosen and not leaves[key].issubset(covered):
                            search((*chosen, key), covered | leaves[key])
                return
            if len(chosen) >= len(existing):
                return
            first = min(missing, key=lambda k: (pool[k]['start_char'], k))
            for key in sorted(menu):
                if first in leaves[key] and key not in chosen:
                    search((*chosen, key), covered | leaves[key])

        search((), frozenset())
        alternatives.append(list(found.values()))
    if states > MAX_STATES:
        return baseline, {**old_trace, 'context_completion': 'state_budget_preserve_baseline'}



    terms = set(tokens(expanded_query(query)))
    df = Counter(t for x in inventory for t in set(tokens(x['text'])))
    weights = {t: math.log(1+(len(inventory)-df[t]+.5)/(df[t]+.5)) for t in terms}
    extra_score = {key: sum(weights[t] for t in terms & set(tokens(item['text'])))
                   for key, item in pool.items() if key not in required}

    def objective(items):
        union = frozenset(k for item in items for k in leaf_ids(item, catalog))
        extra = union - required
        return (sum(extra_score[k] for k in extra), len(extra), -payload_bytes(items))

    best, best_score = baseline, objective(baseline)
    combinations = 1
    for rows in alternatives:
        combinations *= len(rows)
    if combinations > MAX_STATES:
        return baseline, {**old_trace, 'context_completion': 'combination_budget_preserve_baseline'}
    for choice in product(*alternatives):
        items = [x for rows in choice for x in rows]
        if len(items) > 4 or payload_bytes(items) > 12000:
            continue
        score = objective(items)
        if score > best_score:
            best, best_score = items, score
    union = frozenset(k for x in best for k in leaf_ids(x, catalog))
    if not required.issubset(union):
        raise EvidenceFault('complete_selection_lost_original_evidence')
    for item in best:
        catalog.validate(item)
    return best, {'policy': 'complete_sections_v1', 'baseline_ids': [x['id'] for x in baseline],
                  'selected_ids': [x['id'] for x in best], 'preserved_leaf_ids': sorted(required),
                  'added_leaf_ids': sorted(union-required), 'states': states, 'combinations': combinations,
                  'uses_answer_keys': False, 'all_leaves_from_admitted_inventory': True}


class CompleteSectionEvidenceBackend(SectionEvidenceBackend):
    def select(self, candidates):
        selected, trace = select_complete_sections(candidates, self.inventory.get(), self.query.get(), self.section_index, self.catalog)
        self.selection.set(trace)
        return selected

    def public_status(self):
        return {**super().public_status(), 'evidence_selection': 'complete_sections_v1', 'development_candidate': True}

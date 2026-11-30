"""Prevent duplicate replacement and finalize evidence packing after allocation.

The retained selector is unchanged. Compact-only mode preserves every retained
character range; replacement variants are separate development candidates.
"""
from local_guardrail.evidence_lock import EvidenceFault
from .complementary_context import complementary_context, contains_ranges, materialize, valid_length
from .hybrid_retrieval import EmbeddingUnavailable
from .retrieval_r14 import payload_bytes
from .section_allocation import AllocationFeatures, MAX_ANCHORS, SectionAllocationBackend, rerank_sections


def restore_before_replacement(selected, trace, inventory, catalog):
    changes = (trace or {}).get('allocation', {}).get('replacement', {}).get('changes', [])
    if len(changes) > 1:
        raise EvidenceFault('novel_unexpected_replacement_count')
    result = list(selected); pool = {item['id']: item for item in inventory}
    if len(pool) != len(inventory):
        raise EvidenceFault('novel_duplicate_inventory')
    for change in changes:
        positions = [i for i, item in enumerate(result) if item['id'] == change['added_id']]
        if len(positions) != 1:
            raise EvidenceFault('novel_replacement_receipt_mismatch')
        result[positions[0]] = materialize(catalog.entries[change['removed_id']], pool, catalog)
    for item in result:
        catalog.validate(item)
    return result


def novel_replacement(selected, inventory, query, index, catalog, budget):
    """Same retained B criteria, with an explicit marginal-source check.

    A replacement wholly contained in the other retained references contributes
    no new source text and cannot consume a slot. No answer facts are consulted.
    """
    features = AllocationFeatures(inventory, query, index); pool = features.pool
    for item in selected:
        catalog.validate(item)
        if not all(key in pool for key in catalog.views.get(item['id'], (item['id'],))):
            raise EvidenceFault('novel_unadmitted_baseline')
    trace = {'policy': 'novel_replacement_v1', 'uses_answer_keys': False, 'changes': [],
             'fully_redundant_candidates_rejected': 0}
    if not selected:
        return selected, trace
    before_terms = set().union(*(features.terms(item) for item in selected))
    anchors = rerank_sections([], inventory, query, index, features)[:MAX_ANCHORS]
    selected_ids = {item['id'] for item in selected}; options = {}
    for anchor in anchors:
        for key in (catalog.completions.get(anchor['id']), catalog.neighbors.get(anchor['id']), anchor['id']):
            if key is None or key in options or key in selected_ids:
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
    best, best_gain, change = selected, 0., None
    for position, old in enumerate(selected):
        others = [*selected[:position], *selected[position+1:]]
        old_topics = features.topic_documents.get(old['document_id'], set()) & features.replacement_topics
        for key, item in sorted(options.items()):
            new_topics = features.topic_documents.get(item['document_id'], set()) & features.replacement_topics
            if not new_topics > old_topics or features.score(item) < 1.5*features.score(old):
                continue
            if contains_ranges([item], others):
                trace['fully_redundant_candidates_rejected'] += 1
                continue
            proposed = [*selected[:position], item, *selected[position+1:]]
            if len(proposed) > 4 or payload_bytes(proposed) > 12000:
                continue
            after_terms = set().union(*(features.terms(piece) for piece in proposed))
            if not before_terms <= after_terms:
                continue
            gain = features.score(item)-features.score(old)
            if gain > best_gain:
                best, best_gain = proposed, gain
                change = {'removed_id': old['id'], 'added_id': key, 'removed_score': features.score(old),
                          'added_score': features.score(item), 'query_terms_preserved': True,
                          'contributes_new_source_text': True}
    if change: trace['changes'].append(change)
    return best, trace


class NovelSectionEvidenceBackend(SectionAllocationBackend):
    def __init__(self, *args, novel_mode, **kwargs):
        if novel_mode not in {'compact', 'replace', 'combined'}:
            raise ValueError('unknown_novel_context_mode')
        super().__init__(*args, allocation_mode='b', **kwargs)
        self.novel_mode = novel_mode

    def select(self, candidates):
        retained = super().select(candidates); trace = self.selection.get()
        inventory, query = self.inventory.get(), self.query.get()
        selected = retained
        novel = {'policy': 'post_allocation_v1', 'mode': self.novel_mode, 'uses_answer_keys': False,
                 'retained_selected_ids': [item['id'] for item in retained]}
        if (self.request_status() or {}).get('fallback'):
            self.selection.set({**trace, 'novel_context': {**novel, 'fallback': 'primary_retrieval_failed'}})
            return retained
        if self.novel_mode in {'replace', 'combined'} and trace.get('policy') != 'general_comparison_overview_section_v3':
            before = restore_before_replacement(retained, trace, inventory, self.catalog)
            selected, replacement = novel_replacement(before, inventory, query, self.section_index, self.catalog, self.context_budget)
            novel['replacement'] = replacement
        if self.novel_mode in {'compact', 'combined'}:
            try:
                selected, finalization = complementary_context(selected, inventory, query, self.catalog, self.context_budget,
                    self.hybrid.encoder if self.hybrid else None)
                novel['finalization'] = finalization
            except EmbeddingUnavailable:
                selected = retained
                novel['fallback'] = 'post_allocation_embedding_failed'
        if self.novel_mode == 'compact' and not contains_ranges(retained, selected):
            raise EvidenceFault('novel_compaction_lost_retained_text')
        novel['selected_ids'] = [item['id'] for item in selected]
        self.selection.set({**trace, 'selected_ids': [item['id'] for item in selected], 'novel_context': novel})
        return selected

    def public_status(self):
        return {**super().public_status(), 'evidence_selection': 'post_allocation_v1', 'novel_mode': self.novel_mode,
                'preserves_all_prior_character_ranges': self.novel_mode == 'compact', 'development_candidate': True}

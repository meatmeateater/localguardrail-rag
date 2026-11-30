"""Pinned document-overview windows, compared separately from the retained selector.

Uses source headings as boundaries. Candidate bodies contain only exact source
text and are counted/selected only when all contributing leaves were admitted.
"""
from collections import Counter
from dataclasses import replace
import math
from types import MappingProxyType

from local_guardrail.evidence_lock import EvidenceFault
from .budgeted_context import BudgetedCatalog, merged_ranges
from .complementary_context import contains_ranges, materialize, valid_length
from .novel_context import NovelSectionEvidenceBackend
from .retrieval_r14 import payload_bytes
from .section_allocation import AllocationFeatures, GENERIC, normalize
from .support_ranking import tokens

MAX_PREFIX_CHARACTERS = 2048
MAX_PREFIX_WINDOWS = 12
MAX_SECTION_WINDOWS = 256
MAX_PACKING_STATES = 4096


class OverviewCatalog(BudgetedCatalog):
    def __init__(self, base, section_index):
        if section_index.base is not base:
            raise EvidenceFault('overview_section_catalog_mismatch')
        self.retained = BudgetedCatalog(base)
        self.base = base
        self.entries = dict(self.retained.entries)
        self.views = dict(self.retained.views)
        self.neighbors = self.retained.neighbors
        self.completions = self.retained.completions
        self.context_choices = self.retained.context_choices
        self.legacy = self.retained.legacy
        coordinates = dict(getattr(self.retained, 'coordinates', {})); menus = {}; section_menus = {}
        grouped = {}
        for entry in base.entries.values(): grouped.setdefault(entry.document_id, []).append(entry)
        for doc, leaves in grouped.items():
            leaves.sort(key=lambda entry: (entry.start_char, entry.id))
            first = leaves[0]; source = base.document_inputs[doc]
            if first.start_char != 0: continue

            if coordinates and coordinates[first.id]['start'] != 0: continue
            endpoints = {start for start, title in section_index.headings.get(doc, ())
                         if 0 < start <= MAX_PREFIX_CHARACTERS}
            if len(source) <= MAX_PREFIX_CHARACTERS: endpoints.add(len(source))
            keys = []
            for end in sorted(endpoints)[:MAX_PREFIX_WINDOWS]:
                if end <= first.end_char:
                    if first.id not in keys: keys.append(first.id)
                    continue
                cursor, required = 0, []
                while cursor < end:
                    eligible = [entry for entry in leaves if entry.start_char <= cursor < entry.end_char]
                    if not eligible:
                        following = min((entry.start_char for entry in leaves if entry.start_char > cursor), default=end)
                        if following < end and source[cursor:following].isspace():
                            cursor = following
                            continue
                        required = []; break
                    leaf = min(eligible, key=lambda entry: (-entry.end_char, entry.start_char, entry.id))
                    required.append(leaf); cursor = leaf.end_char
                if len(required) < 2: continue
                key = f'overview:{doc}:{end}'
                if len(key) > 80: continue
                self.entries[key] = replace(first, id=key, chunk_id=key, text=source[:end], start_char=0, end_char=end,
                    raw_spans=tuple(dict.fromkeys(span for leaf in required for span in leaf.raw_spans)))
                self.views[key] = tuple(leaf.id for leaf in required)
                keys.append(key)
                if coordinates: coordinates[key] = {**coordinates[first.id], 'end': end}
            menus[doc] = tuple(keys)



            boundaries = sorted({0, len(source), *(start for start, title in section_index.headings.get(doc, ()))})
            section_keys = []
            for i, start in enumerate(boundaries[:-1]):
                for end in boundaries[i+1:]:
                    if end-start > MAX_PREFIX_CHARACTERS: break
                    if len(section_keys) >= MAX_SECTION_WINDOWS: break
                    cursor, required = start, []
                    while cursor < end:
                        eligible = [leaf for leaf in leaves if leaf.start_char <= cursor < leaf.end_char]
                        if not eligible:
                            following = min((leaf.start_char for leaf in leaves if leaf.start_char > cursor), default=end)
                            if following < end and source[cursor:following].isspace():
                                cursor = following; continue
                            required = []; break
                        leaf = min(eligible, key=lambda leaf: (-leaf.end_char, leaf.start_char, leaf.id))
                        required.append(leaf); cursor = leaf.end_char
                    if not required: continue
                    key = f'section:{doc}:{start}-{end}'
                    if len(key) > 80: continue
                    self.entries[key] = replace(first, id=key, chunk_id=key, text=source[start:end],
                        start_char=start, end_char=end,
                        raw_spans=tuple(dict.fromkeys(span for leaf in required for span in leaf.raw_spans)))
                    self.views[key] = tuple(leaf.id for leaf in required)
                    section_keys.append(key)
                    if coordinates: coordinates[key] = {**coordinates[first.id], 'start': start, 'end': end}
            section_menus[doc] = tuple(section_keys)
        self.entries = MappingProxyType(self.entries)
        self.prefixes = MappingProxyType(menus)
        self.section_windows = MappingProxyType(section_menus)
        if coordinates: self.coordinates = MappingProxyType(coordinates)

    def validate(self, item):


        ids = self.views.get(item['id'], ())
        if not (item['id'].startswith('section:') and len(ids) == 1):
            return super().validate(item)
        expected = self.entries[item['id']]; leaves = item.get('_source_items')
        if type(leaves) is not list or tuple(leaf['id'] for leaf in leaves) != ids:
            raise EvidenceFault('section_leaf_binding_changed')
        self.base.validate(leaves[0])
        from .support_documents import source_bindings
        if item.get('_source_bindings') != source_bindings(leaves):
            raise EvidenceFault('section_revalidation_binding_changed')
        if any(item[key] != getattr(expected, key) for key in ('document_id', 'title', 'section', 'text', 'start_char', 'end_char')):
            raise EvidenceFault('section_text_or_span_changed')
        if item['version'] != leaves[0]['version']: raise EvidenceFault('section_version_changed')
        return expected


def remove_contained(items):
    """Keep exact source unions, preferring the earlier item on equal ranges."""
    result = []
    for i, item in enumerate(items):
        contained = any(other['document_id'] == item['document_id']
            and other['start_char'] <= item['start_char'] and other['end_char'] >= item['end_char']
            and ((other['start_char'], other['end_char']) != (item['start_char'], item['end_char']) or j < i)
            for j, other in enumerate(items) if j != i)
        if not contained: result.append(item)
    return result


def source_characters(items):
    return sum(end-start for spans in merged_ranges(items).values() for start, end in spans)


def complete_section_count(sections, items):
    ranges = merged_ranges(items)
    return sum(any(a <= section['start_char'] and b >= section['end_char']
                   for a, b in ranges.get(section['document_id'], ())) for section in sections)


def overview_replacement(selected, inventory, query, index, catalog, budget, *, search_policy='retained'):
    if search_policy not in {'retained', 'fair', 'constraints', 'complete'}: raise ValueError('unknown_overview_search_policy')
    constrained = search_policy in {'constraints', 'complete'}
    features = AllocationFeatures(inventory, query, index); pool = features.pool
    for item in selected:
        catalog.validate(item)
        if not all(key in pool for key in catalog.views.get(item['id'], (item['id'],))):
            raise EvidenceFault('overview_unadmitted_baseline')
    trace = {'policy': search_policy+'_overview_section_packing_v1' if search_policy != 'retained' else 'overview_section_packing_v1',
             'uses_answer_keys': False, 'changes': [], 'packing_states': 0, 'prefix_search': []}
    counts = Counter(item['document_id'] for item in selected)
    dominant = {doc for doc, count in counts.items() if count >= 3}
    if not dominant: return selected, trace
    bodies = {}
    for item in inventory: bodies.setdefault(item['document_id'], []).append(normalize(item['text']))
    bodies = {doc: '\n'.join(parts) for doc, parts in bodies.items()}
    title_terms = {doc: (set(tokens(normalize(next(item['title'] for item in inventory if item['document_id'] == doc))))
                        & features.full) - GENERIC for doc in dominant}
    dominant = {doc for doc in dominant if any(sum(term in body for body in bodies.values()) <= max(2, len(bodies)//2)
                                             for term in title_terms[doc])}
    if not dominant: return selected, trace
    before_terms = set().union(*(features.terms(item) for item in selected))
    def heading_terms(items):
        return {term for item in items for term in features.replacement_topics
                if term in normalize(index.features(item)['heading'])}
    before_headings = heading_terms(selected)



    anchors, information_units = [], []
    for doc in sorted(dominant):
        boundaries = sorted({0, len(index.base.document_inputs[doc]),
                             *(start for start, title in index.headings.get(doc, ()))})
        for start, end in zip(boundaries, boundaries[1:]):
            section = {'document_id': doc, 'start_char': start, 'end_char': end}
            if contains_ranges([section], selected):
                anchors.append(section)
            if search_policy == 'complete' and contains_ranges([section], inventory):
                text = index.base.document_inputs[doc][start:end]
                if features.terms({'text': text}): information_units.append(section)
    best, best_score, change = selected, None, None
    for doc in sorted(dominant):
        fixed = [item for item in selected if item['document_id'] != doc]
        protected = [anchor for anchor in anchors if anchor['document_id'] == doc]
        if not protected: continue
        required_terms = sorted(before_terms) if constrained else []
        required_headings = sorted(before_headings) if constrained else []
        def constraint_mask(item):
            mask = sum(1 << i for i, anchor in enumerate(protected)
                       if item['start_char'] <= anchor['start_char'] and item['end_char'] >= anchor['end_char']
                       and item['document_id'] == anchor['document_id'])
            terms, headings = features.terms(item), heading_terms([item])
            mask |= sum(1 << (len(protected)+i) for i, term in enumerate(required_terms) if term in terms)
            mask |= sum(1 << (len(protected)+len(required_terms)+i) for i, term in enumerate(required_headings) if term in headings)
            return mask
        menu = {}
        for key in dict.fromkeys([*(item['id'] for item in selected if item['document_id'] == doc),
                                  *catalog.section_windows.get(doc, ())]):
            entry = catalog.entries[key]
            if not all(leaf in pool for leaf in catalog.views.get(key, (key,))): continue
            mask = constraint_mask({'document_id': entry.document_id, 'start_char': entry.start_char,
                                    'end_char': entry.end_char, 'text': entry.text})
            if mask and valid_length(budget, query, entry.text):
                menu[key] = (mask, materialize(entry, pool, catalog))
        full = (1 << (len(protected)+len(required_terms)+len(required_headings)))-1
        prefixes = []
        for key in catalog.prefixes.get(doc, ()):
            if key in {item['id'] for item in selected}: continue
            entry = catalog.entries[key]
            if not all(leaf in pool for leaf in catalog.views.get(key, (key,))): continue
            if not valid_length(budget, query, entry.text): continue
            prefix = materialize(entry, pool, catalog)
            if contains_ranges([prefix], selected): continue
            prefix_mask = constraint_mask(prefix)
            if constrained:
                for item in fixed: prefix_mask |= constraint_mask(item)
            prefixes.append((key, entry, prefix, prefix_mask))

        for number, (key, entry, prefix, prefix_mask) in enumerate(prefixes):
            started = trace['packing_states']
            available = MAX_PACKING_STATES-started
            allowance = available//(len(prefixes)-number) if search_policy != 'retained' else available
            seen = set()

            def search(chosen, covered):
                nonlocal best, best_score, change
                if trace['packing_states']-started >= allowance: return
                if constrained:
                    signature = tuple(sorted(chosen))
                    if signature in seen: return
                    seen.add(signature)
                trace['packing_states'] += 1
                proposed = remove_contained([prefix, *fixed, *(menu[k][1] for k in chosen)])
                if len(proposed) > 4 or payload_bytes(proposed) > 12000: return
                if covered != full:
                    if len(proposed) >= 4: return
                    missing = [i for i in range(full.bit_length()) if not covered & (1 << i)]
                    first = (min(missing, key=lambda i: (sum(bool(mask & (1 << i)) for mask, item in menu.values()), i))
                             if constrained else missing[0])
                    options = sorted((k for k, (mask, _) in menu.items() if mask & (1 << first) and k not in chosen),
                        key=lambda k: (-(menu[k][0] & ~covered).bit_count() if constrained else -menu[k][0].bit_count(),
                                       payload_bytes([menu[k][1]]), k))
                    for candidate in options: search((*chosen, candidate), covered | menu[candidate][0])
                    return
                if not contains_ranges(anchors, proposed): return
                after_terms = set().union(*(features.terms(item) for item in proposed))
                if not before_terms <= after_terms or not before_headings <= heading_terms(proposed): return
                overlap = source_characters(selected)+source_characters(proposed)-source_characters([*selected,*proposed])
                lost = source_characters(selected)-overlap
                information = complete_section_count(information_units, proposed)
                score = (math.fsum(features.weights[term] for term in sorted(after_terms)), information, -lost, -payload_bytes(proposed), entry.end_char)
                if best_score is None or score > best_score:
                    best, best_score = proposed, score
                    change = {'added_id': key, 'removed_ids': [item['id'] for item in selected if item['id'] not in {x['id'] for x in proposed}],
                              'prefix_end': entry.end_char, 'old_source_characters_not_retained': lost,
                              'query_terms_preserved': True, 'matched_headings_preserved': True,
                              'complete_sections_preserved': anchors,
                              'complete_query_sections_before': complete_section_count(information_units, selected),
                              'complete_query_sections_after': information}
            search((), prefix_mask)
            trace['prefix_search'].append({'prefix_id': key, 'allocated_states': allowance,
                'used_states': trace['packing_states']-started})
    if change: trace['changes'].append(change)
    return best, trace


class OverviewEvidenceBackend:
    """Compose the frozen backend; do not let new catalog entries alter it."""
    @property
    def name(self):

        return self.retained_backend.name

    def __init__(self, catalog, section_index, *, context_budget, search_policy='retained', **kwargs):
        if not isinstance(catalog, OverviewCatalog): raise EvidenceFault('overview_catalog_required')
        if search_policy not in {'retained', 'fair', 'constraints', 'complete'}: raise ValueError('unknown_overview_search_policy')
        self.search_policy = search_policy
        self.catalog, self.section_index, self.context_budget = catalog, section_index, context_budget
        self.retained_backend = NovelSectionEvidenceBackend(catalog.retained, section_index, context_budget=context_budget,
            novel_mode='replace', **kwargs)
        self.inventory = self.retained_backend.inventory; self.query = self.retained_backend.query
        self.selection = self.retained_backend.selection; self.current = self.retained_backend.current

    def __call__(self, chunks, query, limit): return self.retained_backend(chunks, query, limit)

    def select(self, candidates):
        if not candidates:
            self.selection.set({'policy': 'overview_windows_v1', 'selected_ids': [],
                                'overview': {'status': 'no_admitted_candidates', 'uses_answer_keys': False}})
            return []
        retained = self.retained_backend.select(candidates); trace = self.selection.get()
        if (self.request_status() or {}).get('fallback'):
            self.selection.set({**trace, 'overview': {'fallback': 'primary_retrieval_failed'}})
            return retained
        if trace.get('policy') == 'general_comparison_overview_section_v3': return retained
        selected, overview = overview_replacement(retained, self.inventory.get(), self.query.get(),
            self.section_index, self.catalog, self.context_budget,
            **({'search_policy': self.search_policy} if self.search_policy != 'retained' else {}))
        self.selection.set({**trace, 'selected_ids': [item['id'] for item in selected], 'overview': overview})
        return selected

    def request_status(self): return self.retained_backend.request_status()
    def required_document_sides(self): return self.retained_backend.required_document_sides()
    def comparison_plan(self): return self.retained_backend.comparison_plan()
    def public_status(self):
        return {**self.retained_backend.public_status(), 'evidence_selection': 'overview_windows_v1',
                'overview_search_policy': self.search_policy, 'development_candidate': True, 'new_context_requires_inspection': True}

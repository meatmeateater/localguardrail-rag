"""Complete cut source sentences without discarding any retained evidence.

The raw catalog remains the authority. Extra characters are materialized only
when every required source leaf was admitted by SQL and injection inspection.
No reference question, answer, label or target span is used at runtime.
"""
from collections import defaultdict
import copy
from dataclasses import replace
import hashlib
import re
from types import MappingProxyType

from local_guardrail.evidence_lock import EvidenceFault
from .context_evidence import NeighborCatalog
from .complete_selection import CompleteSectionEvidenceBackend, select_complete_sections
from .retrieval_r14 import payload_bytes

CONTEXT_ALLOWANCE = 128
SENTENCE_END = re.compile(r'[。！？!?；;\n]')


def completed_span(text, start, end):
    """Include whole adjacent sentences within a per-edge allowance.

    Taking the outermost complete boundary also retains a nearby definition or
    condition. Neither edge consumes the other's allowance; the shared payload
    budget is enforced when the view is materialized.
    """
    left, right = start, end
    if start and not SENTENCE_END.fullmatch(text[start-1]):
        boundaries = list(SENTENCE_END.finditer(text, max(0, start-CONTEXT_ALLOWANCE), start))
        proposed = boundaries[0].end() if boundaries else 0
        if start-proposed <= CONTEXT_ALLOWANCE:
            left = proposed
    if end < len(text) and not SENTENCE_END.fullmatch(text[end-1]):
        boundaries = list(SENTENCE_END.finditer(text, end, min(len(text), end+CONTEXT_ALLOWANCE)))
        if boundaries:
            right = boundaries[-1].end()
        elif len(text)-end <= CONTEXT_ALLOWANCE:
            right = len(text)
    return left, right


class SentenceCatalog(NeighborCatalog):
    def __init__(self, base):
        super().__init__(base)


        self.legacy = NeighborCatalog(base)
        texts = getattr(base, 'document_inputs', None)
        if not isinstance(texts, (dict, MappingProxyType)):
            raise EvidenceFault('sentence_source_text_required')
        by_document = defaultdict(list)
        for entry in base.entries.values():
            text = texts.get(entry.document_id)
            if not isinstance(text, str) or text[entry.start_char:entry.end_char] != entry.text:
                raise EvidenceFault('sentence_source_not_bound')
            by_document[entry.document_id].append(entry)
        for leaves in by_document.values():
            leaves.sort(key=lambda e: (e.start_char, e.end_char, e.id))
        entries, coordinates = dict(self.entries), dict(getattr(self, 'coordinates', {}))
        self.completions = {}
        for original in self.legacy.entries.values():
            source = texts[original.document_id]
            start, end = completed_span(source, original.start_char, original.end_char)
            if (start, end) == (original.start_char, original.end_char):
                continue
            cursor, selected = start, []
            while cursor < end:
                eligible = [e for e in by_document[original.document_id] if e.start_char <= cursor < e.end_char]
                if not eligible:
                    selected = []
                    break
                leaf = min(eligible, key=lambda e: (-e.end_char, e.start_char, e.id))
                selected.append(leaf)
                cursor = leaf.end_char
            if len(selected) < 2:
                continue
            key = original.id+'-sentence'
            entry = replace(original, id=key, chunk_id=key, text=source[start:end], start_char=start, end_char=end,
                            raw_spans=tuple(dict.fromkeys(span for leaf in selected for span in leaf.raw_spans)))
            entries[key] = entry
            self.views[key] = tuple(e.id for e in selected)
            self.completions[original.id] = key
            if coordinates:
                first = selected[0]
                offset = base.coordinates[first.id]['start']-first.start_char
                coordinates[key] = {**base.coordinates[first.id], 'start': offset+start, 'end': offset+end}
        self.entries = MappingProxyType(entries)
        self.completions = MappingProxyType(self.completions)
        if coordinates:
            self.coordinates = MappingProxyType(coordinates)


def complete_sentences(selected, inventory, catalog):
    from .support_documents import source_bindings
    pool = {x['id']: x for x in inventory}
    if len(pool) != len(inventory):
        raise EvidenceFault('sentence_duplicate_inventory')
    result, trace = list(selected), []
    for position, old in enumerate(selected):
        key = catalog.completions.get(old['id'])
        if not key:
            continue
        ids = catalog.views[key]
        if not all(leaf in pool for leaf in ids):
            trace.append({'id': old['id'], 'status': 'retained_unadmitted_neighbor'})
            continue
        entry = catalog.entries[key]
        leaves = [copy.deepcopy(pool[leaf]) for leaf in ids]
        expanded = {**copy.deepcopy(old), 'id': key, 'chunk_id': key, 'text': entry.text,
                    'start_char': entry.start_char, 'end_char': entry.end_char,
                    '_source_items': leaves, '_source_bindings': source_bindings(leaves),
                    'chunk_sha256': hashlib.sha256(entry.text.encode()).hexdigest()}
        proposed = [*result[:position], expanded, *result[position+1:]]
        if len(proposed) > 4 or payload_bytes(proposed) > 12000:
            trace.append({'id': old['id'], 'status': 'retained_payload_budget'})
            continue
        catalog.validate(expanded)
        if (entry.start_char > old['start_char'] or entry.end_char < old['end_char']
                or entry.text[old['start_char']-entry.start_char:old['end_char']-entry.start_char] != old['text']):
            raise EvidenceFault('sentence_completion_lost_original_text')
        result = proposed
        trace.append({'id': old['id'], 'expanded_id': key, 'status': 'completed',
                      'prefix_characters': old['start_char']-entry.start_char,
                      'suffix_characters': entry.end_char-old['end_char']})
    return result, trace


class SentenceSectionEvidenceBackend(CompleteSectionEvidenceBackend):
    def __init__(self, catalog, section_index, **kwargs):
        if not isinstance(catalog, SentenceCatalog):
            raise EvidenceFault('sentence_catalog_required')
        super().__init__(catalog, section_index, **kwargs)

    def select(self, candidates):
        inventory = self.inventory.get()
        selected, trace = select_complete_sections(candidates, inventory, self.query.get(), self.section_index, self.catalog.legacy)
        completed, completion = complete_sentences(selected, inventory, self.catalog)
        self.selection.set({**trace, 'selected_ids': [x['id'] for x in completed], 'sentence_completion': completion})
        return completed

    def public_status(self):
        return {**super().public_status(), 'evidence_selection': 'sentence_sections_v1',
                'maximum_extra_characters_per_edge': CONTEXT_ALLOWANCE}

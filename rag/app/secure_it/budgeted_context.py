"""Grow retained source context within explicit token and evidence budgets.

The selection objective sees only the question and admitted source text. The
original spans must be retained. Pinned V2 tokenization is a length check only,
not model inference, permission, or a claim of semantic safety.
"""
from collections import Counter
import copy
from dataclasses import replace
import hashlib
from itertools import product
import json
import math
from pathlib import Path
from types import MappingProxyType

from local_guardrail.evidence_lock import EvidenceFault
from .p8_contract import MANIFEST_SHA
from .retrieval_r14 import payload_bytes
from .section_selection import expanded_query
from .sentence_context import SentenceCatalog, SentenceSectionEvidenceBackend, SENTENCE_END
from .support_ranking import tokens

ALLOWANCE = 512
ALLOWANCE_STEPS = (256, 512)
MAX_COMBINATIONS = 4096


class PinnedV2TokenBudget:
    """Separate selection-budget counts from the actual wrapped guard input."""
    def __init__(self, package, max_tokens=1024):
        if type(max_tokens) is not int or max_tokens not in {512, 1024}:
            raise ValueError('invalid_context_token_budget')
        package = Path(package)
        manifest = package/'manifest.json'
        if hashlib.sha256(manifest.read_bytes()).hexdigest() != MANIFEST_SHA:
            raise EvidenceFault('context_tokenizer_manifest_changed')
        metadata = json.loads(manifest.read_text(encoding='utf-8'))
        files = {row['path']: row for row in metadata['files']}
        self.pins = {}
        for relative in ('runtime.json', 'base/tokenizer.json'):
            path = package/relative
            expected = files[relative]
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if path.is_symlink() or path.stat().st_size != expected['bytes'] or actual != expected['sha256']:
                raise EvidenceFault('context_tokenizer_asset_changed')
            self.pins[relative] = actual
        self.config = json.loads((package/'runtime.json').read_text(encoding='utf-8'))
        from tokenizers import Tokenizer
        self.tokenizer = Tokenizer.from_file(str(package/'base/tokenizer.json'))
        self.tokenizer.no_padding()
        self.tokenizer.no_truncation()
        self.max_tokens = max_tokens
        self.observed_max = 0
        self.observed_full_max = 0

    def _count(self, task, document):
        text = json.dumps({'schema': self.config['template_schema'], 'trusted_context': {
            'task': task, 'document_source': self.config['source_boundary'], 'policy': self.config['fixed_policy']},
            'untrusted_document': document}, ensure_ascii=False, separators=(',', ':'))
        return len(self.tokenizer.encode(text).ids)

    def count(self, task, document):

        count = self._count(task, document)
        self.observed_max = max(self.observed_max, count)
        return count

    def count_document(self, task, item):
        from .guardrails import document_inspection_text
        count = self._count(task, document_inspection_text(item))
        self.observed_full_max = max(self.observed_full_max, count)
        return count


def larger_bounds(text, start, end, allowance=ALLOWANCE):
    if start <= allowance:
        left = 0
    else:
        boundaries = list(SENTENCE_END.finditer(text, start-allowance, start))
        left = boundaries[0].end() if boundaries else start
    boundaries = list(SENTENCE_END.finditer(text, end, min(len(text), end+allowance)))
    right = len(text) if len(text)-end <= allowance else boundaries[-1].end() if boundaries else end
    return left, right


class BudgetedCatalog(SentenceCatalog):
    def __init__(self, base):
        super().__init__(base)
        entries, coordinates = dict(self.entries), dict(getattr(self, 'coordinates', {}))
        by_document = {}
        for item in base.entries.values():
            by_document.setdefault(item.document_id, []).append(item)
        menus = {}


        for original in list(self.entries.values()):
            source = base.document_inputs[original.document_id]
            if not (0 <= original.start_char < original.end_char <= len(source)):
                raise EvidenceFault('invalid_budgeted_source_span')
            bounds = set()
            for allowance in ALLOWANCE_STEPS:
                left, right = larger_bounds(source, original.start_char, original.end_char, allowance)
                bounds.update({(left, original.end_char), (original.start_char, right), (left, right)})
            candidates = []
            for start, end in sorted(bounds):
                if (start, end) == (original.start_char, original.end_char):
                    continue
                cursor, leaves = start, []
                while cursor < end:
                    eligible = [e for e in by_document[original.document_id] if e.start_char <= cursor < e.end_char]
                    if not eligible:
                        leaves = []
                        break
                    leaf = min(eligible, key=lambda e: (-e.end_char, e.start_char, e.id))
                    leaves.append(leaf)
                    cursor = leaf.end_char
                if len(leaves) < 2:
                    continue
                key = original.id+f'-ctx{start}-{end}'

                if len(key) > 80:
                    continue
                entries[key] = replace(original, id=key, chunk_id=key, text=source[start:end], start_char=start, end_char=end,
                    raw_spans=tuple(dict.fromkeys(span for leaf in leaves for span in leaf.raw_spans)))
                self.views[key] = tuple(e.id for e in leaves)
                if coordinates:
                    offset = base.coordinates[leaves[0].id]['start']-leaves[0].start_char
                    coordinates[key] = {**base.coordinates[leaves[0].id], 'start': offset+start, 'end': offset+end}
                candidates.append(key)
            menus[original.id] = tuple(candidates)
        self.entries = MappingProxyType(entries)
        self.context_choices = MappingProxyType(menus)
        if coordinates:
            self.coordinates = MappingProxyType(coordinates)


def merged_ranges(items):
    grouped = {}
    for item in items:
        grouped.setdefault(item['document_id'], []).append((item['start_char'], item['end_char']))
    output = {}
    for doc, ranges in grouped.items():
        merged = []
        for start, end in sorted(ranges):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        output[doc] = merged
    return output


def expand_with_budget(selected, inventory, query, catalog, budget):
    from .support_documents import source_bindings
    pool = {x['id']: x for x in inventory}
    if len(pool) != len(inventory):
        raise EvidenceFault('budgeted_context_duplicate_inventory')
    for original in selected:
        if not all(k in pool for k in catalog.views.get(original['id'],(original['id'],))):
            raise EvidenceFault('budgeted_context_unadmitted_baseline')
        catalog.validate(original)
    menus, notes = [], []
    for original in selected:
        choices = [original]
        for key in catalog.context_choices.get(original['id'], ()):
            ids = catalog.views[key]
            if not all(k in pool for k in ids):
                continue
            entry = catalog.entries[key]
            count = budget.count(query, entry.text)
            if type(count) is not int or count <= 0:
                raise EvidenceFault('invalid_context_token_count')
            if count > budget.max_tokens:
                notes.append({'id': key, 'status': 'over_token_budget', 'tokens': count})
                continue
            leaves = [copy.deepcopy(pool[k]) for k in ids]
            item = {**copy.deepcopy(original), 'id': key, 'chunk_id': key, 'text': entry.text,
                    'start_char': entry.start_char, 'end_char': entry.end_char, '_source_items': leaves,
                    '_source_bindings': source_bindings(leaves), 'chunk_sha256': hashlib.sha256(entry.text.encode()).hexdigest()}
            catalog.validate(item)
            choices.append(item)
        menus.append(choices)
    combinations = math.prod(len(menu) for menu in menus)
    if combinations > MAX_COMBINATIONS:
        return selected, {'policy': 'budgeted_context_v1', 'fallback': 'combination_budget', 'uses_answer_keys': False}
    baseline = merged_ranges(selected)
    wanted = set(tokens(expanded_query(query)))
    df = Counter(t for item in inventory for t in set(tokens(item['text'])))
    weights = {t: math.log(1+(len(inventory)-df[t]+.5)/(df[t]+.5)) for t in wanted}

    option_info = {}
    empty_bytes = payload_bytes([])
    for menu in menus:
        for item in menu:
            if item['id'] in option_info:
                continue
            start, end = item['start_char'], item['end_char']
            cursor, added, terms = start, [], set()
            doc = item['document_id']
            for old_start, old_end in baseline.get(doc, []):
                if old_end <= cursor or old_start >= end:
                    continue
                if old_start > cursor:
                    added.append((cursor, old_start))
                    terms.update(tokens(catalog.base.document_inputs[doc][cursor:old_start]))
                cursor = max(cursor, old_end)
            if cursor < end:
                added.append((cursor, end))
                terms.update(tokens(catalog.base.document_inputs[doc][cursor:end]))
            option_info[item['id']] = (frozenset(wanted & terms), doc, added, payload_bytes([item])-empty_bytes)

    def score(items):
        additions, ranges, byte_count = set(), {}, empty_bytes+max(0,len(items)-1)*2
        for item in items:
            terms, doc, added, size = option_info[item['id']]
            additions.update(terms); ranges.setdefault(doc, []).extend(added); byte_count += size
        characters = 0
        for pieces in ranges.values():
            cursor = -1
            for start, end in sorted(pieces):
                characters += max(0, end-max(start,cursor)); cursor = max(cursor,end)
        return math.fsum(weights[t] for t in sorted(additions)), characters, -byte_count

    best, best_score = selected, score(selected)
    for choices in product(*menus):
        items = list(choices)
        value = score(items)
        if len(items) > 4 or -value[2] > 12000:
            continue
        if value > best_score:
            best, best_score = items, value
    for old, new in zip(selected, best, strict=True):
        if (old['document_id'] != new['document_id'] or new['start_char'] > old['start_char'] or new['end_char'] < old['end_char']
                or new['text'][old['start_char']-new['start_char']:old['end_char']-new['start_char']] != old['text']):
            raise EvidenceFault('budgeted_context_lost_original_text')
    if payload_bytes(best) != -best_score[2] or payload_bytes(best) > 12000:
        raise EvidenceFault('budgeted_context_payload_accounting_changed')
    return best, {'policy': 'budgeted_context_v1', 'before_ids': [x['id'] for x in selected],
                  'selected_ids': [x['id'] for x in best], 'combinations': combinations, 'budget_rejections': notes,
                  'added_unique_characters': best_score[1], 'max_serialized_tokens': budget.max_tokens, 'uses_answer_keys': False}


class BudgetedSectionEvidenceBackend(SentenceSectionEvidenceBackend):
    def __init__(self, catalog, section_index, *, context_budget, **kwargs):
        if not isinstance(catalog, BudgetedCatalog) or context_budget is None:
            raise EvidenceFault('explicit_budgeted_catalog_and_token_budget_required')
        if (type(context_budget.max_tokens) is not int or context_budget.max_tokens not in {512,1024}
                or not callable(context_budget.count)):
            raise EvidenceFault('invalid_context_token_budget')
        super().__init__(catalog, section_index, **kwargs)
        self.context_budget = context_budget

    def select(self, candidates):
        retained = super().select(candidates)
        trace = self.selection.get()
        selected, completion = expand_with_budget(retained, self.inventory.get(), self.query.get(), self.catalog, self.context_budget)
        self.selection.set({**trace, 'selected_ids': [x['id'] for x in selected], 'budgeted_context': completion})
        return selected

    def public_status(self):
        return {**super().public_status(), 'evidence_selection': 'budgeted_sections_v1',
                'max_serialized_context_tokens': self.context_budget.max_tokens, 'maximum_extra_characters_per_edge': ALLOWANCE}

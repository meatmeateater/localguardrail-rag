"""Explicit local graduation profile: native V2 + current evidence selector.

No provider clients or answer keys enter the live retrieval path.
"""
import hashlib
import json
import secrets
import time
from types import MappingProxyType

from local_guardrail.evidence_lock import Evidence, PinnedCatalog
from .db import Store
from .documents import parse_document
from .scm_corpus import PRODUCT_ID
from .security import create_user
from .support_documents import ingest_support
from .support_policy import CAPABILITIES, grant_support
from .support_schemas import SupportDocumentInput
from local_guardrail.p8_horizon import P8HorizonGuard
from .p8_contract import RULES_EXPERIMENT_2048


class GraduationDocumentGuard(P8HorizonGuard):
    """Distinct serving identity; never misreports rules-only input as V5."""
    def __init__(self, *, client):
        from local_guardrail.contextual import build_injection_guard
        super().__init__(mode='experiment', base=build_injection_guard('rules'), client=client, max_sequence_tokens=2048)
        self.profile = RULES_EXPERIMENT_2048

    def p8_info(self):
        return {**super().p8_info(), 'input_profile': 'rules'}

    def public_status(self):
        return {**super().public_status(), 'backend': 'p8_document_model_with_rules_input'}


class GraduationCorpus(PinnedCatalog):
    def __init__(self, sources):
        self.snapshot_id = 'rag-v2-full-20261029-v1'
        self.binding_key = 'offline-public-development'
        self.manifest_sha = hashlib.sha256(json.dumps(sources['documents'], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.review_sha = hashlib.sha256(b'AI provisional, not human gold').hexdigest()
        entries, coordinates, documents = {}, {}, {}
        for doc in sources['documents']:
            parsed = parse_document(doc['text'].encode())
            if parsed['text'] != doc['text']:
                raise ValueError('source_parser_changed')
            documents[doc['id']] = doc['text']
            for i, chunk in enumerate(parsed['chunks']):
                key = f"support:{doc['id']}:v1:{i}"
                entries[key] = Evidence(key, key, doc['id'], doc['title'], chunk['section'], chunk['text'],
                                       chunk['start_char'], chunk['end_char'], doc['source_url'], ())
                coordinates[key] = {'source_id': doc['source_id'], 'start': doc['source_base_offset']+chunk['start_char'],
                                    'end': doc['source_base_offset']+chunk['end_char']}
        self.entries = MappingProxyType(entries)
        self.coordinates = MappingProxyType(coordinates)
        self.document_inputs = MappingProxyType(documents)


def seed_graduation(database, catalog, documents):
    if database.exists():
        raise ValueError('preserve_existing_database')
    store = Store(database)
    password = secrets.token_urlsafe(24)
    uid = create_user(store, 'graduation-demo', password)
    until = time.time()+86400
    with store.connect(write=True) as conn:
        for account in ('account-a', 'account-b'):
            conn.execute('INSERT INTO customer_accounts VALUES(?,?,?,1)', ('demo-company', account, '合成展示客戶'))
        conn.execute("INSERT INTO support_catalog VALUES(?,?,?,?,?,?,?,'active',?,1)",
                     ('demo-company', PRODUCT_ID, catalog.snapshot_id, catalog.binding_key, '官方公開手冊／研究展示', catalog.manifest_sha, catalog.review_sha, until))
    for capability in CAPABILITIES:
        grant_support(store, uid, 'demo-company', 'account-a', capability, 0, until)
    for doc in documents:
        ingest_support(store, SupportDocumentInput(document_id=doc['id'], title=doc['title'], text=doc['text'],
            scope='shared', audience='customer', kind='product_manual', product_version=catalog.binding_key,
            owner_label='Official public source; synthetic account', effective_from=0, effective_until=until), 'demo-company')
        metadata = {'product_id': PRODUCT_ID, 'snapshot_id': catalog.snapshot_id, 'url': doc['source_url'],
                    'manifest_sha256': catalog.manifest_sha, 'review_sha256': catalog.review_sha,
                    'human_expert_approved': False, 'public_release_approved': False}
        with store.connect(write=True) as conn:
            conn.execute('INSERT INTO support_source_metadata VALUES(?,?,?,?,?,?)',
                         ('demo-company', doc['id'], 1, PRODUCT_ID, catalog.snapshot_id, json.dumps(metadata, ensure_ascii=False)))
            for entry in catalog.entries.values():
                if entry.document_id == doc['id']:
                    conn.execute('INSERT INTO support_chunk_metadata VALUES(?,?,?)',
                                 ('demo-company', entry.id, json.dumps({'chunk_id': entry.chunk_id,
                                    'text_sha256': hashlib.sha256(entry.text.encode()).hexdigest()})))
    return password


def build_live_app(settings, evidence, client, package, embedding_directory):
    from .budgeted_context import PinnedV2TokenBudget
    from .evidence_app import create_evidence_app
    from .evidence_needs import EvidenceNeedsBackend
    from .hybrid_retrieval import LocalE5
    from .overview_context import OverviewCatalog
    from .section_selection import SectionIndex
    sources = evidence.data['rag_sources']
    base = GraduationCorpus(sources)
    index = SectionIndex(base, sources['headings'])
    catalog = OverviewCatalog(base, index)
    backend = EvidenceNeedsBackend(catalog, index,
        context_budget=PinnedV2TokenBudget(package, max_tokens=1024),
        encoder_factory=lambda: LocalE5(embedding_directory))


    guard = GraduationDocumentGuard(client=client)
    app = create_evidence_app(settings, catalog, ranking='bm25', retrieval_backend=backend,
                              injection_guard=guard, scope_policy='documentation', max_body_bytes=65536)
    return app

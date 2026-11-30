"""Contiguous two-chunk views, pinned to authorized source leaves.

Only supplied SQL/V2-admitted leaves can form a view. No new factual text,
source permissions or embedding inventory are created by context expansion.
"""
import copy
from contextvars import ContextVar
from dataclasses import replace
import hashlib
from types import MappingProxyType

from local_guardrail.evidence_lock import EvidenceFault
from .main_retrieval import MainHybridBackend
from .retrieval_r14 import payload_bytes


class NeighborCatalog:
    def __init__(self,base):
        self.base=base;entries=dict(base.entries);self.views={};self.neighbors={}
        for first in base.entries.values():
            following=sorted((e for e in base.entries.values() if e.document_id==first.document_id and e.start_char>first.start_char and e.start_char<=first.end_char),key=lambda e:e.start_char)
            if not following:continue
            second=following[0];overlap=first.end_char-second.start_char
            if overlap>0 and first.text[-overlap:]!=second.text[:overlap]:raise EvidenceFault('neighbor_overlap_changed')
            key=first.id+'-next';text=first.text+second.text[overlap:]
            entry=replace(first,id=key,chunk_id=key,text=text,end_char=second.end_char,
                raw_spans=tuple(dict.fromkeys(first.raw_spans+second.raw_spans)))
            entries[key]=entry;self.views[key]=(first.id,second.id);self.neighbors[first.id]=key
        self.entries=MappingProxyType(entries)
        if hasattr(base,'coordinates'):
            self.coordinates=dict(base.coordinates)
            for key,(a,b) in self.views.items():self.coordinates[key]={**base.coordinates[a],'end':base.coordinates[b]['end']}
    def __getattr__(self,key):return getattr(self.base,key)
    def validate(self,item):
        if item['id'] not in self.views:return self.base.validate(item)
        expected=self.entries[item['id']];leaves=item.get('_source_items')
        if type(leaves) is not list or tuple(x['id'] for x in leaves)!=self.views[item['id']]:raise EvidenceFault('context_leaf_binding_changed')
        for leaf in leaves:self.base.validate(leaf)
        from .support_documents import source_bindings
        if item.get('_source_bindings')!=source_bindings(leaves):raise EvidenceFault('context_revalidation_binding_changed')
        for key in ['document_id','title','section','text','start_char','end_char']:
            if item[key]!=getattr(expected,key):raise EvidenceFault('context_text_or_span_changed')
        if item['version']!=leaves[0]['version'] or item['document_id']!=leaves[1]['document_id']:raise EvidenceFault('context_version_changed')
        return expected


def pack_neighbors(ranked,inventory,catalog,*,maximum_bytes=12000):
    by_id={x['id']:x for x in inventory};selected=[];covered=set();trace=[]
    from .support_documents import source_bindings
    for anchor in ranked[:20]:
        if anchor['id'] in covered:continue
        item=anchor;leaf_ids=(anchor['id'],)
        view_id=catalog.neighbors.get(anchor['id'])
        if view_id and all(key in by_id for key in catalog.views[view_id]):
            leaf_ids=catalog.views[view_id];leaves=[by_id[key] for key in leaf_ids];entry=catalog.entries[view_id]
            item={**copy.deepcopy(anchor),'id':entry.id,'text':entry.text,'start_char':entry.start_char,'end_char':entry.end_char,
                '_source_items':copy.deepcopy(leaves),'_source_bindings':source_bindings(leaves),
                'chunk_sha256':hashlib.sha256(entry.text.encode()).hexdigest()}
        if payload_bytes([*selected,item])>maximum_bytes:continue
        catalog.validate(item);selected.append(item);covered.update(leaf_ids)
        trace.append({'id':item['id'],'leaf_ids':list(leaf_ids)})
        if len(selected)==4:break
    return selected,trace


class NeighborEvidenceBackend(MainHybridBackend):
    def __init__(self,catalog,**kwargs):
        super().__init__(**kwargs);self.catalog=catalog
        self.inventory=ContextVar('context-inventory-'+str(id(self)),default=None)
        self.selection=ContextVar('context-selected-'+str(id(self)),default=None)
    def __call__(self,chunks,query,limit):
        self.inventory.set(list(chunks))
        return super().__call__(chunks,query,limit)
    def select(self,candidates):
        selected,trace=pack_neighbors(candidates,self.inventory.get(),self.catalog);self.selection.set(trace)
        return selected
    def public_status(self):return {**super().public_status(),'evidence_selection':'contiguous_neighbors_v1','new_context_requires_inspection':True}

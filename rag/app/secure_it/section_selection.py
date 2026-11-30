"""Query-only document/section selection over SQL- and guard-admitted leaves.

Headings are pinned source metadata, never new instructions or permissions.
No answer key, source ID preference, or text outside the admitted pool is used.
"""
from collections import defaultdict
from contextvars import ContextVar
from types import MappingProxyType
import re
from local_guardrail.evidence_lock import EvidenceFault
from .context_evidence import NeighborEvidenceBackend,pack_neighbors
from .support_ranking import rank_chunks,tokens
from .retrieval_r14 import IDENTIFIER
from .retrieval_r14 import payload_bytes

REFERENCES=re.compile(r'^(相關資訊|相關文章|另請參閱|其他資源|相關內容)$')
ALIASES=(('跨公司','公司間'),('權屬','所有權'),('入庫','產品收貨'))


def expanded_query(query):


    return query+' '+' '.join(b for a,b in ALIASES if a in query)


def query_facets(query):
    text=re.sub(r'[？?。]$','',query.strip())
    if re.search(r'差異|差別|不同|比較',text):
        pieces=re.split(r'與|和|跟|相比',text,maxsplit=1)
        if len(pieces)==2:
            cleaned=[re.sub(r'(的目的|有什麼不同|有何不同|差異是什麼|差別是什麼)$','',x).strip() for x in pieces]
            if all(len(x)>=3 for x in cleaned):return cleaned
    pieces=re.split(r'適用(?:於)?|能用於|可用於',text,maxsplit=1)
    if len(pieces)==2 and all(len(x)>=3 for x in pieces):return [pieces[0],pieces[1].rstrip('嗎呢')]
    return [query]


class SectionIndex:
    def __init__(self,catalog,headings):
        self.base=catalog
        self.headings={}
        for doc,rows in headings.items():
            if doc not in catalog.document_inputs:raise EvidenceFault('section_unknown_document')
            text=catalog.document_inputs[doc];previous=-1;checked=[]
            for row in rows:
                if set(row)!={'start','title'} or type(row['start']) is not int or row['start']<=previous or not row['title'] or text[row['start']:row['start']+len(row['title'])]!=row['title']:
                    raise EvidenceFault('section_heading_not_bound')
                previous=row['start'];checked.append((row['start'],row['title']))
            self.headings[doc]=tuple(checked)
        self.headings=MappingProxyType(self.headings)
    def features(self,item):
        headings=self.headings.get(item['document_id'],())
        a,b=item['start_char'],item['end_char'];active='';reference_start=None
        for start,title in headings:
            if start<=a:active=title
            if REFERENCES.fullmatch(title) and reference_start is None:reference_start=start
        local=[title for start,title in headings if a<=start<b]
        fraction=max(0,b-max(a,reference_start))/max(1,b-a) if reference_start is not None else 0
        return {'heading':' '.join(dict.fromkeys([active,*local])),'reference_fraction':fraction}


def section_order(ranked,inventory,query,index):
    """One anchor per semantic query facet, then content/novelty fill.

    Original Hybrid ranks remain a feature and are preserved in the trace.
    Reference sections are penalized rather than deleted from the corpus.
    """
    if len({x['id'] for x in inventory})!=len(inventory):raise EvidenceFault('section_duplicate_inventory')
    by_id={x['id']:x for x in inventory}
    if any(x['id'] not in by_id for x in ranked):raise EvidenceFault('section_rank_outside_admitted_pool')
    if len(inventory)>200:return list(ranked),{'skipped':'candidate_budget','uses_answer_keys':False}
    identifiers={x.lower() for x in IDENTIFIER.findall(query)}
    inventory=[x for x in inventory if all(v in (x['title']+' '+x.get('section','')+' '+x['text']).lower() for v in identifiers)]
    ranks={x['id']:i for i,x in enumerate(ranked,1)};facets=query_facets(query)
    metadata={x['id']:index.features(x) for x in inventory};chosen=[];trace=[]



    def queue(part):
        body=[{**x,'title':'','section':''} for x in inventory]
        lexical=rank_chunks(body,expanded_query(part),'bm25',len(body));lex={x['id']:i for i,x in enumerate(lexical,1)}
        terms=set(tokens(expanded_query(part)));scores={};docs=defaultdict(list)
        for x in inventory:
            feature=metadata[x['id']];key=x['id']
            coverage=len(terms&set(tokens(x['text'])))/max(1,len(terms))
            heading=len(terms&set(tokens(feature['heading'])))/max(1,len(terms))
            score=(1/(20+lex[key]) if key in lex else 0)+.04*coverage+.025*heading+(0.25/(20+ranks[key]) if key in ranks else 0)
            score*=1-.9*feature['reference_fraction']
            scores[key]=score;docs[x['document_id']].append(score)
        docscore={doc:max(values)+.2*sum(sorted(values,reverse=True)[:2])/min(2,len(values)) for doc,values in docs.items()}
        order=sorted(inventory,key=lambda x:(-docscore[x['document_id']],-scores[x['id']],ranks.get(x['id'],999),x['id']))
        return order,scores,docscore
    for facet in facets:
        order,scores,docs=queue(facet)
        candidate=next((x for x in order if x['id'] not in {c['id'] for c in chosen} and scores[x['id']]>0),None)
        if candidate:
            chosen.append(candidate);trace.append({'id':candidate['id'],'facet':facet,'score':scores[candidate['id']],
                'document_score':docs[candidate['document_id']],**metadata[candidate['id']]})
    order,scores,docs=queue(query)


    rest=sorted((x for x in order if scores[x['id']]>0 and x['id'] not in {c['id'] for c in chosen}),key=lambda x:(-scores[x['id']],ranks.get(x['id'],999),x['id']))
    result=chosen+rest
    return result,{'facets':facets,'anchors':trace,'original_hybrid_ids':[x['id'] for x in ranked],
        'section_order_ids':[x['id'] for x in result],'uses_answer_keys':False}


class SectionEvidenceBackend(NeighborEvidenceBackend):
    def __init__(self,catalog,section_index,**kwargs):
        if section_index.base is not catalog.base:raise EvidenceFault('section_catalog_mismatch')
        super().__init__(catalog,**kwargs);self.section_index=section_index
        self.query=ContextVar('section-query-'+str(id(self)));self.diagnosis=ContextVar('section-diagnosis-'+str(id(self)))
    def __call__(self,chunks,query,limit):
        self.query.set(query);ranked=super().__call__(chunks,query,limit)
        self.diagnosis.set({'original_hybrid_ids':[x['id'] for x in ranked]})
        return ranked
    def select(self,candidates):
        selected,trace=select_sections(candidates,self.inventory.get(),self.query.get(),self.section_index,self.catalog);self.selection.set(trace)
        return selected
    def required_document_sides(self):
        trace=self.selection.get()
        if type(trace) is dict and trace.get('policy')=='general_comparison_overview_section_v3':
            return frozenset(row['document_id'] for row in trace['matched_sections'])
        return frozenset()
    def comparison_plan(self):
        trace=self.selection.get()
        if type(trace) is dict and trace.get('policy')=='general_comparison_overview_section_v3':
            subjects=query_facets(self.query.get())
            return [{'subject':subject,'document_id':row['document_id']} for subject,row in zip(subjects,trace['matched_sections'],strict=True)]
        return None
    def public_status(self):return {**super().public_status(),'evidence_selection':'conservative_sections_v2','query_aliases_are_not_answer_facts':True}


def select_sections(ranked,inventory,query,index,catalog):
    """Conservative repair: preserve valid baseline prose, replace link lists.

    A separate facet may add one missing document. Coherent preceding context
    fills vacancies before unrelated documents, without reading unadmitted text.
    """
    comparison=general_comparison(inventory,query,index,catalog)
    if comparison is not None:return comparison
    baseline,_=pack_neighbors(ranked,inventory,catalog)
    chosen=[x for x in baseline if index.features(x)['reference_fraction']<.5]
    ordered,diagnosis=section_order(ranked,inventory,query,index)
    pool={x['id']:x for x in inventory};trace={'baseline_ids':[x['id'] for x in baseline],
        'removed_reference_views':[x['id'] for x in baseline if x not in chosen],
        'facet_changes':[],'policy':'conservative_sections_v2','uses_answer_keys':False}
    def add(item,replace_last=False):
        if any(x['id']==item['id'] for x in chosen):return False
        target=chosen[:-1] if replace_last and len(chosen)==4 else chosen
        if len(target)>=4 or payload_bytes([*target,item])>12000:return False
        chosen[:]=[*target,item];return True
    for anchor in diagnosis.get('anchors',[]) if len(query_facets(query))>1 else []:
        doc=pool[anchor['id']]['document_id']
        if any(x['document_id']==doc for x in chosen):continue
        terms=set(tokens(expanded_query(anchor['facet'])))
        body=set(tokens(pool[anchor['id']]['text']))
        if len(terms&body)/max(1,len(terms))<.25:continue


        candidates=[x for x in ranked if x['document_id']==doc and index.features(x)['reference_fraction']<.5]
        if not candidates:candidates=[pool[anchor['id']]]
        views,_=pack_neighbors(candidates[:1],inventory,catalog)
        if views and add(views[0],replace_last=True):trace['facet_changes'].append({'facet':anchor['facet'],'id':views[0]['id']})

    for selected in list(reversed(chosen)):
        if len(chosen)>=4:break
        leaves=catalog.views.get(selected['id'],(selected['id'],));first=pool.get(leaves[0])
        previous=sorted((x for x in inventory if first and x['document_id']==first['document_id'] and x['start_char']<first['start_char'] and x['end_char']>=first['start_char']),key=lambda x:-x['start_char'])
        if previous:
            views,_=pack_neighbors(previous[:1],inventory,catalog)
            if views and index.features(views[0])['reference_fraction']<.5:add(views[0])
    for item in ordered:
        if len(chosen)>=4:break
        views,_=pack_neighbors([item],inventory,catalog)
        if views and index.features(views[0])['reference_fraction']<.5:add(views[0])
    trace['selected_ids']=[x['id'] for x in chosen]
    return chosen,trace


def comparison_terms(text):

    for a,b in [('產品收料單','產品收貨'),('產品收據','產品收貨'),('權屬','所有權'),('入庫','產品收貨')]:text=text.replace(a,b)
    return set(tokens(re.sub(r'一般|普通|正常|標準|的','',text)))


def general_comparison(inventory,query,index,catalog):
    """Overview + relevant section conclusion for an explicit general comparison.

    Only activate when both query facets match distinct source headings with
    high overlap. The general policy never embeds question IDs/source choices.
    """
    if len(inventory)>200 or not re.search(r'一般|普通|正常|標準',query) or not re.search(r'差異|差別|不同|比較',query):return None
    facets=query_facets(query)
    if len(facets)!=2:return None
    identifiers={v.lower() for v in IDENTIFIER.findall(query)}
    pool={x['id']:x for x in inventory if all(v in (x['title']+' '+x.get('section','')+' '+x['text']).lower() for v in identifiers)}
    documents={x['document_id'] for x in pool.values()};matches=[]
    for facet in facets:
        wanted=comparison_terms(facet);candidates=[]
        if not wanted:return None
        for doc in documents:
            headings=index.headings.get(doc,())
            for i,(start,title) in enumerate(headings):
                if REFERENCES.fullmatch(title):continue
                terms=comparison_terms(title);hit=len(wanted&terms)
                if hit/max(1,len(wanted))<.5 or hit/max(1,len(terms))<.5:continue
                score=hit/len(wanted)+hit/len(terms)
                end=headings[i+1][0] if i+1<len(headings) else len(index.base.document_inputs[doc])
                candidates.append((score,doc,start,end,title))
        if not candidates:return None
        candidates.sort(key=lambda x:(-x[0],x[2],x[1]))
        best=candidates[0]
        if any(other[1]!=best[1] and best[0]-other[0]<.15 for other in candidates[1:]):return None
        matches.append(best)
    if matches[0][1]==matches[1][1]:return None
    chosen=[];trace=[]
    for score,doc,start,end,title in matches:
        leaves=sorted((x for x in pool.values() if x['document_id']==doc),key=lambda x:x['start_char'])
        if not leaves or leaves[0]['start_char']!=0:return None
        overview,_=pack_neighbors(leaves[:1],list(pool.values()),catalog)
        views=[e for key,e in catalog.entries.items() if key in catalog.views and e.document_id==doc
            and e.start_char<end<=e.end_char and all(cid in pool for cid in catalog.views[key])]
        if not views:return None
        tail=min(views,key=lambda e:(e.end_char-end,e.start_char,e.id))
        ending,_=pack_neighbors([pool[catalog.views[tail.id][0]]],list(pool.values()),catalog)
        for item in [*overview,*ending]:
            if item['id'] not in {x['id'] for x in chosen}:chosen.append(item)
        trace.append({'document_id':doc,'heading':title,'start':start,'end':end,'match_score':score})
    if not 2<=len(chosen)<=4 or payload_bytes(chosen)>12000:return None
    return chosen,{'policy':'general_comparison_overview_section_v3','selected_ids':[x['id'] for x in chosen],
        'matched_sections':trace,'uses_answer_keys':False,'all_leaves_from_admitted_inventory':True}

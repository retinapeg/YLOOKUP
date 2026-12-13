import re, json
from app import retrieval as r
from app.evals import rag
from pathlib import Path
from app.ingestion import ingest_pack
import numpy as np
from time import perf_counter
orig=r.index_text
def labels(c):
    if c.is_archived or c.is_untrusted_instruction or not c.page: return orig(c)
    lines=[line.strip() for line in c.text.splitlines() if re.match(r'^\s*[A-Za-z ]{2,30}:\s*\S',line)]
    topics=[]
    if any(re.match(r'(?:capital call(?: amount)?|amount due|call amount|drawdown amount):',l,re.I) for l in lines):
        topics.append('Capital call notice. Investor contribution requested. Capital amount due.')
    if any(re.match(r'(?:payment due(?: date)?|due date|payment deadline):',l,re.I) for l in lines):
        topics.append('Capital call notice. Payment deadline and due date for paying the call.')
    if topics:
        return '\n'.join([*topics,*lines,c.source])
    return orig(c)
emb=r.FastEmbedEmbedder()
print(emb.embed_query('warm').shape)
orig_index=r.HybridIndex
class Ix:
  embedder=emb
  def __init__(self):
    self.ix={}
  def get(self,paths):
    if str(paths) not in self.ix:
        docs=ingest_pack(paths)
        chunks=[chunk for doc in docs for chunk in doc.chunks]
        matches=[]
        for subdir in Path('../diagnostic').iterdir():
            if not subdir.is_dir():continue
            meta=json.loads((subdir/'meta.json').read_text())
            if {d['document_id'] for d in meta['documents']}=={d.document_id for d in docs}:
                ix=orig_index.load(subdir,emb)
                if list(ix.chunks)==chunks:
                    matches.append(ix)
        if matches:
            vecs=np.copy(matches[0].embeddings)
            changed=[i for i,c in enumerate(chunks) if labels(c)!=orig(c)]
            if changed:vecs[changed]=emb.embed_documents([labels(chunks[i]) for i in changed])
            self.ix[str(paths)]=orig_index(chunks,vecs,emb)
        else:
            print("build",paths)
            self.ix[str(paths)]=orig_index.build(docs,emb)
    return self.ix[str(paths)]
r.index_text=labels
ix=Ix()
packs=rag._verified_packs()
r1=rag._qa(rag._development_questions(packs),ix)
r2=rag._extraction(packs,ix)
for part in (r1,r2):
 print(part['failed_cases'][:20])
 for mode in ('bm25','dense','hybrid'):
    scores=part['summary'][mode]['all']
    print(mode,{k:v.get('numerator') for k,v in scores.items() if isinstance(v,dict) and 'numerator' in v})

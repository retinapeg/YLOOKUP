import re, json
from app import retrieval as r
from app.evals import rag
from pathlib import Path
from app.ingestion import ingest_pack
import numpy as np
from time import perf_counter
orig=r.index_text
def labels(c):
    extra=[]
    if re.search(r'(?im)^\s*(?:capital call amount|amount due|capital contribution|drawdown amount)\s*:',c.text):
        extra.append('Capital call notice. Capital requested from the investor. Contribution amount due.')
    if re.search(r'(?im)^\s*(?:payment )?due date\s*:',c.text):
        extra.append('Payment deadline. Date the capital call must be paid.')
    if extra and not c.is_archived and not c.is_untrusted_instruction:
        return '\n'.join([*extra, orig(c)])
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

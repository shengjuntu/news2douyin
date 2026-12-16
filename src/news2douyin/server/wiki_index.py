"""Read-only, per-workspace index of synchronized Wiki pages and their declared edges."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from hashlib import sha256
import math
import re
from threading import RLock
import unicodedata

from sqlalchemy import select

from ..storage.wiki_schema import revision as R
from . import wiki_pages as pages
from .wiki_core import current_heads, row_info


def norm(text):
    return unicodedata.normalize('NFKC',text).casefold()


# No online tokenizer. Keep short Latin identifiers intact and use adjacent CJK pairs.
HAN = r'\u3400-\u9fff\U00020000-\U0003134f'
WORDS = re.compile(f'[{HAN}]+|[^\\W_{HAN}]+')
IS_HAN = re.compile(f'[{HAN}]')


def tokens(text):
    for run in WORDS.finditer(text):
        word = run[0]
        if IS_HAN.match(word):
            if len(word)==1:
                yield word
            else:
                for i in range(len(word)-1):
                    yield word[i:i+2]
        else:
            yield word[:80]


@dataclass(frozen=True)
class Passage:
    start: int
    end: int
    line: int
    column: int
    text: str


def passages(body, size=580):
    """Retain exact slices, with 1-based Markdown source positions for verifiable quotes."""
    start = 0
    line = col = 1
    while start<len(body):
        end = min(len(body),start+size)
        if end<len(body):
            split = body.rfind('\n',start+size//2,end)
            if split<0:
                split = max(body.rfind(c,start+size//2,end) for c in '。！？. ')
            if split!=-1:
                end = split+1
        segment = body[start:end]
        if segment.strip():
            yield Passage(start,end,line,col,norm(segment))
        # A long line may split a search phrase. Overlap only when split mid-line.
        advance = end-48 if end<len(body) and not segment.endswith('\n') else end
        consumed = body[start:advance]
        line += consumed.count('\n')
        col = len(consumed)-consumed.rfind('\n') if '\n' in consumed else col+len(consumed)
        start = advance


@dataclass(frozen=True)
class Document:
    page: pages.Page
    version: int
    sources: list
    relations: list
    parts: tuple
    fields: tuple
    actor: str = ""

    @classmethod
    def from_row(cls,page,row):
        # Some imported or legacy pages provide relationships without a source list.
        meta = {'sources': [], 'relations': [], **row_info(row)}
        labels = '\n'.join(' '.join([r['kind'],r['target'],r['note']]) for r in meta['relations'])
        sources = '\n'.join(s['name']+' '+s['position'] for s in meta['sources'])
        fields = tuple(map(norm,(page.title,page.path,labels,sources)))
        return cls(page,row.id,meta['sources'],meta['relations'],tuple(passages(page.body)),fields,row.actor)

    def brief(self):
        return dict(path=self.page.path,title=self.page.title[:220],version=self.version,
                    href=self.page.href,version_href='/wiki/version/'+str(self.version),
                    base=self.page.rev,source_count=len(self.sources))

    def quote(self,part):
        raw = self.page.body[part.start:part.end]
        return dict(text=raw,start=part.start,end=part.end,line=part.line,column=part.column,
                    end_line=part.line+raw.rstrip('\n').count('\n'))


@dataclass(frozen=True)
class Link:
    origin: str
    target: str
    kind: str
    note: str
    via: str
    candidates: tuple

    @property
    def resolved(self):
        return self.candidates[0] if len(self.candidates)==1 else None

    def export(self):
        return dict(origin=self.origin,target=self.target,kind=self.kind,note=self.note,via=self.via,
                    resolved=self.resolved,match_count=len(self.candidates),candidates=self.candidates[:8])


class Snapshot:
    def __init__(self,docs,waiting,skipped):
        self.docs = docs
        self.postings = defaultdict(list)
        self.links = defaultdict(list)
        self.issues = defaultdict(list)
        edge_count = 0
        digest = sha256()
        lookup = pages.index({p:d.page for p,d in docs.items()})
        for path,doc in docs.items():
            digest.update(f'{doc.version}:{doc.page.rev}\n'.encode())
            for field,text in enumerate(doc.fields):
                for token in set(tokens(text)):
                    self.postings[token].append((path,-1-field,1))
            for n,chunk in enumerate(doc.parts):
                for token,count in Counter(tokens(chunk.text)).items():
                    self.postings[token].append((path,n,min(count,5)))
            references = [(e['target'],e['kind'],e['note'],'relation') for e in doc.relations]
            references += [(t,'引用','','link') for t in doc.page.outgoing]
            for target,kind,note,via in dict.fromkeys(references):
                edge = Link(path,target,kind,note,via,tuple(lookup(target)))
                if not edge.resolved:
                    self.issues[path].append(edge)
                    continue
                self.links[path].append(edge)
                if edge.resolved!=path:
                    self.links[edge.resolved].append(edge)
                edge_count += 1
        for edges in self.links.values():
            edges.sort(key=lambda e:(e.via=='link',e.kind,e.origin,e.resolved,e.note))
        self.info = dict(snapshot=digest.hexdigest(),pages=len(docs),edges=edge_count,
                         unresolved=sum(map(len,self.issues.values())),waiting=waiting,skipped=skipped)

    def rank(self,query):
        """IDF-weighted field and passage matching. A single result per page."""
        phrase = norm(query.strip())
        terms = list(dict.fromkeys(tokens(phrase)))
        if not terms:
            return []
        totals = defaultdict(float)
        coverage = defaultdict(set)
        chunk_scores = defaultdict(Counter)
        reasons = defaultdict(set)
        weights = (4.5,2.4,1.8,1.5)
        for word in terms:
            postings = self.postings.get(word,())
            if len(word)==1 and IS_HAN.match(word):
                postings = []
                for path,d in self.docs.items():
                    postings.extend((path,-1-i,1) for i,s in enumerate(d.fields) if word in s)
                    postings.extend((path,i,1) for i,c in enumerate(d.parts) if word in c.text)
            df = len({p for p,_,_ in postings})
            weight = 1+math.log((1+len(self.docs))/(1+df))
            for path,i,tf in postings:
                coverage[path].add(word)
                if i<0:
                    totals[path] += weights[-1-i]*weight
                    reasons[path].add(('标题','路径','关系','来源')[-1-i])
                else:
                    chunk_scores[path][i] += weight*2*tf/(tf+1)
                    reasons[path].add('正文')
        hits = []
        for path,found in coverage.items():
            d = self.docs[path]
            scores = chunk_scores[path]
            for n in scores:
                if phrase in d.parts[n].text:
                    scores[n] += 4
            best = max(scores,key=lambda n:(scores[n],-n),default=0)
            score = totals[path]+scores[best]
            if phrase==d.fields[0]:
                score += 12
            elif phrase in d.fields[0]:
                score += 6
            score *= (len(found)/len(terms))**1.5
            hits.append(dict(path=path,score=round(score,4),part=best,
                             matched=sorted(reasons[path]),terms=sorted(found)))
        return sorted(hits,key=lambda h:(-h['score'],h['path']))


class ResearchIndex:
    """Only serve pages whose current file and latest committed version agree.

    Compare lightweight stamps and heads each read. Reuse unchanged passages, never
    mutate the snapshot used by an in-flight reader. Rebuild adjacency when aliases change.
    """
    def __init__(self,core):
        self.core = core
        self.lock = RLock()
        self.latest = None
        self.stamps = {}

    def read(self,connection=None):
        with self.lock:
            stamps,skipped = pages.catalog(self.core.root,stamps=True)
            with (self.core.engine.connect() if connection is None else nullcontext(connection)) as conn:
                rows = conn.execute(select(R.c.path,R.c.id,R.c.digest).where(
                    R.c.id.in_(current_heads()))).mappings()
                heads = {r.path:r for r in rows if r.path in stamps}
                key = {p:(stamp,heads[p].id if p in heads else None) for p,stamp in stamps.items()}
                if self.latest and self.stamps==key and self.latest.info['skipped']==len(skipped):
                    return self.latest
                old = self.latest.docs if self.latest else {}
                docs = {}
                pending = {}
                for path,head in heads.items():
                    if path in old and self.stamps.get(path)==key[path]:
                        docs[path] = old[path]
                        continue
                    try:
                        page = pages.load(self.core.root,path)
                    except (OSError,ValueError):
                        continue
                    if page.rev==head.digest:
                        pending[head.id] = page
                ids = list(pending)
                for i in range(0,len(ids),300):
                    for row in conn.execute(select(R.c.id,R.c.details,R.c.actor).where(
                            R.c.id.in_(ids[i:i+300]))).mappings():
                        page = pending[row.id]
                        docs[page.path] = Document.from_row(page,row)
            self.latest = Snapshot(dict(sorted(docs.items())),len(stamps)-len(docs),len(skipped))
            self.stamps = key
            return self.latest

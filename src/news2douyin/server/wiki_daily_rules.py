"""Rule-only routing and disk-backed grouping of repeated references."""
from array import array
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import groupby
import json
import re
import sqlite3

from sqlalchemy import select
from ..dedup.normalize import canonicalize_url
from . import wiki_framework as fw, wiki_goals as goals, wiki_planning as pl
from .wiki_claims import digest
from .wiki_core import encode
from .wiki_index import norm, tokens

MAX_REFS=24
MAX_HITS=32


def _contains(value,word):
    if word.isascii() and word.isalnum():
        return bool(re.search(r'(?<![a-z0-9])'+re.escape(word)+r'(?![a-z0-9])',value))
    return word in value


class Matcher:
    """One inverted index per run. Never join words from different references."""
    def __init__(self,conn):
        self.by_term=defaultdict(list)
        self.rules={}
        self.planned={}
        occupied=set()
        existing=set()
        for q in conn.execute(select(fw.Q,fw.S.c.code).outerjoin(fw.S,fw.S.c.question_id==fw.Q.c.id)
                              .order_by(fw.Q.c.id)).mappings():
            existing.add(q.identity)
            if q.code:
                occupied.add((norm(q.subject),q.domain,q.code))
            self.add('q'+str(q.id),dict(id=q.id,version=q.version,title=q.title,subject=q.subject,
                                        domain=q.domain,state=q.state),pl.groups(q.keywords))
        for (name,domain),goal in goals.resolve(goals.latest(conn)).items():
            for code,level,title,terms in fw.TEMPLATES.get(domain,()):
                if level>goal['target'] or (name,domain,code) in occupied:
                    continue
                try:
                    fields=fw.template_fields(goal['subject'],domain,title,terms,level,goal['priority'])
                except ValueError:
                    # An unsupported subject cannot be used as a keyword. Never
                    # broaden it to a domain-only search.
                    continue
                if fields['identity'] in existing:
                    continue
                key=digest([name,domain,code])
                self.planned[key]=(code,fields)
                self.add(key,dict(proposal=key,subject=goal['subject'],domain=domain,code=code,
                                   title=title,level=level,priority=goal['priority']),pl.groups(fields['keywords']))

    def add(self,key,rule,groups):
        self.rules[key]=rule
        for group in groups:
            # Select the least frequent index term. Full words are checked below.
            anchors=[t for w in group for t in tokens(w)]
            anchor=min(anchors,key=lambda t:len(self.by_term.get(t,())))
            self.by_term[anchor].append((key,group))

    def hits(self,title,body):
        if not self.rules:
            return {}
        fields=(norm(title),norm(body))
        keys=set(tokens(fields[0]))
        keys.update(tokens(fields[1]))
        found={}
        for anchor in sorted(keys & self.by_term.keys()):
            for key,group in self.by_term[anchor]:
                if key in found or not all(any(_contains(f,w) for f in fields) for w in group):
                    continue
                witness=next((v for v in fields if group[-1] in v),fields[0])
                start=max(0,witness.find(group[-1])-60)
                found[key]=dict(self.rules[key],terms=list(group),context=witness[start:start+180])
        return found


def _aliases(src):
    # URL, explicit upstream duplicate relationships and a conservative copy
    # fingerprint. Headline agreement alone is never sufficient.
    if src['url']:
        yield '2'+digest(canonicalize_url(src['url']))
    if src.get('original'):
        yield '1'+digest(src['original'])
    if src.get('article'):
        yield '1'+digest(src['article'])
    if src['kind']!='wiki':
        excerpt=' '.join(norm(src['excerpt']).split())
        title=' '.join(norm(src['title']).split())
        if 40<=len(excerpt)<800 and 8<=len(title)<320 and title!=excerpt:
            yield '3'+digest([title,excerpt])
    fallback='event' if src['kind'] in ('watch','radar') else src['kind']
    yield '4'+digest([fallback,src['source'],src.get('ref'),src.get('article'),src['url']])


class Spool:
    """Only integer parents stay in RAM. Text, alias lookup and ordering spill to disk."""
    def __init__(self,path):
        self.db=sqlite3.connect(path)
        self.db.executescript('''
          PRAGMA journal_mode=OFF;
          PRAGMA synchronous=OFF;
          PRAGMA cache_size=-8192;
          CREATE TABLE refs (n INTEGER PRIMARY KEY, label TEXT, payload TEXT, sig TEXT, root INTEGER);
          CREATE TABLE aliases (label TEXT PRIMARY KEY, n INTEGER) WITHOUT ROWID;
          CREATE TABLE results (key TEXT PRIMARY KEY, route TEXT, digest TEXT, payload TEXT) WITHOUT ROWID;
        ''')
        self.parent=array('q')

    def find(self,i):
        while self.parent[i]!=i:
            self.parent[i]=self.parent[self.parent[i]]
            i=self.parent[i]
        return i

    def append(self,src,matches):
        n=len(self.parent)
        self.parent.append(n)
        aliases=list(_aliases(src))
        for alias in aliases:
            if self.db.execute('INSERT OR IGNORE INTO aliases VALUES (?,?)',(alias,n)).rowcount==0:
                other=self.db.execute('SELECT n FROM aliases WHERE label=?',(alias,)).fetchone()[0]
                a,b=self.find(n),self.find(other)
                self.parent[max(a,b)]=min(a,b)
        data=encode([src,matches])
        self.db.execute('INSERT INTO refs VALUES (?,?,?,?,NULL)',
                        (n,min(aliases),data,sha256(data.encode()).hexdigest()))

    def finish(self,stats,tick):
        self.db.executemany('UPDATE refs SET root=? WHERE n=?',
                            ((self.find(n),n) for n in range(len(self.parent))))
        self.db.execute('CREATE INDEX by_cluster ON refs(root,label,sig)')
        rows=self.db.execute('SELECT root,label,sig,payload FROM refs ORDER BY root,label,sig')
        suggestions=set()
        for index,(_,bucket) in enumerate(groupby(rows,key=lambda r:r[0]),1):
            key,route,payload=self._group(bucket)
            self.db.execute('INSERT INTO results VALUES (?,?,?,?)',(key,route,digest(payload),payload))
            stats[route]+=1
            if route=='proposed':
                suggestions.update(hit['proposal'] for hit in json.loads(payload)['hits'])
            if index%500==0:
                tick('合并转载',index)
        stats['suggestions']=len(suggestions)
        stats['unique']=stats['matched']+stats['proposed']+stats['archive']
        stats['folded']=stats['total']-stats['unique']
        self.db.commit()
        h=sha256(encode(stats).encode())
        for key,sig in self.db.execute('SELECT key,digest FROM results ORDER BY key'):
            h.update((key+sig).encode())
        return h.hexdigest()

    @staticmethod
    def _group(bucket):
        refs=[]
        matches={}
        kinds=Counter()
        identity=None
        h=sha256()
        title=''
        best=99
        for _,label,sig,payload in bucket:
            if identity is None:
                identity=label
            h.update(sig.encode())
            src,hits=json.loads(payload)
            kinds[src['kind']]+=1
            rank={'digest':0,'world':1,'radar':2,'focus':3,'watch':4,'wiki':5}[src['kind']]
            if src.get('original'):
                rank+=10
            if src['title'] and rank<best:
                title=src['title']
                best=rank
            if len(refs)<MAX_REFS:
                refs.append(src)
            for key,hit in hits.items():
                if key not in matches or (matches[key]['source'].get('original') and not src.get('original')):
                    matches[key]=dict(hit,source=src)
        existing=sorted((r for r in matches.values() if 'id' in r),key=lambda r:r['id'])
        pending=sorted((r for r in matches.values() if 'proposal' in r),
                       key=lambda r:(-r['priority'],r['level'],r['proposal'])) if not existing else []
        route='matched' if existing else 'proposed' if pending else 'archive'
        return digest(identity),route,encode(dict(title=title or '未提供标题',counts=dict(kinds),refs=refs,
            hits=(existing or pending)[:MAX_HITS],hit_count=len(existing or pending),signature=h.hexdigest()))


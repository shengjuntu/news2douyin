"""Paired, deterministic scheduling experiments on frozen inputs only."""
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from . import wiki_budget_rules as rules, wiki_goals as goals, wiki_tasks as tasks
from . import wiki_replay_archive as archive
from .wiki_claims import digest

ROOT='/wiki/research-replay'
VERSION='1.7.0/1'
MODES={**tasks.MODES,'mixed':'联合调度'}
POLICIES={'fixed':'固定配额','dynamic':'动态借用'}
SKIPS={'legacy':'仅有原计划','invalid':'快照校验未通过','missing':'未保存'}
PLANS={m+'_'+p:dict(mode=m,policy=p,label=label+' · '+name)
       for m,label in MODES.items() for p,name in POLICIES.items()}


def _day(raw,today):
    try:
        dt=date.fromisoformat(raw)
        if dt.isoformat()==raw and date(1979,1,1)<=dt<=today:
            return dt
    except (ValueError,TypeError):
        pass
    raise ValueError('请选择 1979 年至上海今天的日期。')


def _horizontal(rows):
    # The v1.3 round-robin order is applied separately inside each budget lane.
    turns=Counter()
    for t in sorted(rows,key=tasks._order):
        turns[t['subject']]+=1
        t['turn']=turns[t['subject']]
    return sorted(rows,key=lambda t:(t['turn'],tasks._need(t),t['target'],t['slot_order'],
                                      -t['effective'],t['cost'],t['subject'],t['key']))


def _vertical(rows):
    return sorted(rows,key=tasks._order)


RANK={'depth':_vertical,'breadth':_horizontal,'mixed':rules._ranked}


def _identity(t):
    # New evidence or a different reason to revisit a subject is not a repeat.
    e=t.get('event',{})
    return digest([rules.generation(t),sorted(t['triggers']),t['level'],t['title'],
                   t['reasons'],[d['token'] for d in t['disputes']],e.get('channel'),e.get('reference'),e.get('version'),e.get('sha')])


def _rate(n,d):
    return round(100*n/d,1) if d else None


class Track:
    """One strategy's virtual queue. No writes or assumed execution outcomes."""
    def __init__(self,plan):
        self.mode=plan['mode']
        self.dynamic=plan['policy']=='dynamic'
        self.pending=None
        self.backlog={}
        self.covered=set()
        self.seen=set()
        self.subjects=set()
        self.totals=Counter()
        self.worst=0

    def step(self,frame,focus,identities,entering,details):
        today=date.fromisoformat(frame['day'])
        candidates=frame['rows']
        if self.mode=='depth':
            candidates=[t for t in candidates if t['subject']==focus]
        if self.pending is None:
            self.pending=entering
        params=dict(frame['params'],borrow=int(self.dynamic))
        r=rules.allocate(candidates,self.pending,ranker=RANK[self.mode],**params)
        s=r['stats']
        if s['selected']:
            self.pending=r['pending']
        choices=[]
        previous_coverage=len(self.covered)
        repeated=reviews=0
        for t in r['rows']:
            key=t['key']
            if details is not None:
                details[key]=dict(order=t['order'],status=t['status'],reason=t['why'],
                                  bonus=t['bonus'],borrowed=t['borrowed'])
            if not t['order']:
                continue
            choices.append(key)
            ident=identities[key]
            repeated+=int(ident in self.seen)
            self.seen.add(ident)
            reviews+=int(not {'conflict','review','event'}.isdisjoint(t['triggers']))
            self.covered.add((t['subject'],t['domain']))
            self.subjects.add(t['subject'])
        # Use the same universe for all six policies. A single-country scope
        # leaves out-of-scope work in the global backlog, not in its own queue.
        taken=set(choices)
        self.backlog={identity:self.backlog.get(identity,today)
                      for k,identity in identities.items() if k not in taken}
        longest=(today-min(self.backlog.values())).days if self.backlog else 0
        self.worst=max(self.worst,longest)
        row=dict(budget=s['total'],cost=s['used'],selected=s['selected'],events=s['event']['selected'],
                 research=s['research']['used'],event=s['event']['used'],reviews=reviews,repeats=repeated,
                 borrowed=s['research']['borrowed']+s['event']['borrowed'])
        self.totals.update(row)
        return dict(row,coverage=len(self.covered),added=len(self.covered)-previous_coverage,
                    backlog=len(self.backlog),oldest=longest,choice_hash=digest(choices),
                    original=choices==frame['selected'])

    def summary(self,available):
        t=self.totals
        return dict(t,oldest=self.worst,backlog=len(self.backlog),coverage=len(self.covered),
                    countries=len(self.subjects),available=available,coverage_pct=_rate(len(self.covered),available),
                    repeat_pct=_rate(t['repeats'],t['selected']),use_pct=_rate(t['cost'],t['budget']))


def _subject(rows):
    eligible=[t for t in rows if not t['blocked']]
    return min(eligible or rows,key=lambda t:(-t['priority'],t['subject'],t['key']))['subject']


def _details(frame,outcomes,selected):
    detail=[]
    outside=dict(order=0,status='outside',reason='不在纵深对象范围内',bonus=0,borrowed=0)
    for t in frame['rows']:
        key=t['key']
        choices={p:v.get(key,outside) for p,v in outcomes.items()}
        a=choices[selected+'_fixed']
        b=choices[selected+'_dynamic']
        change=('gain' if b['order'] and not a['order'] else 'loss' if a['order'] and not b['order']
                else 'move' if a['order']!=b['order'] else 'same')
        detail.append(dict(t,change=change,choices=choices))
    detail.sort(key=lambda t:(['gain','loss','move','same'].index(t['change']),
                t['choices'][selected+'_dynamic']['order'] or 999999,t['key']))
    return detail


def report(core,*,start='',end='',subject='',day='',mode='mixed',budget=None):
    today=goals.local_day()
    last=_day(end,today) if end else today
    first=_day(start,today) if start else last-timedelta(days=6)
    if first>last or (last-first).days>=31:
        raise ValueError('每次回放需选择连续 1 至 31 天。')
    if mode not in MODES:
        raise ValueError('未知调度安排。')
    if day and not first<=_day(day,today)<=last:
        raise ValueError('明细日期需在回放区间内。')
    if budget is not None:
        rules.settings(budget=budget)
    dates=[(first+timedelta(days=i)).isoformat() for i in range((last-first).days+1)]
    tracks={k:Track(p) for k,p in PLANS.items()}
    daily=[]
    skipped={}
    available=set()
    subjects=set()
    focus=subject.strip()
    detail=[]
    cutoff=datetime.now(timezone.utc)
    selected_day=''
    with core.engine.connect() as conn:
        tasks._snapshot(conn)
        for current,f,reason in archive.frames(conn,dates[0],dates[-1],cutoff):
            if f is None:
                skipped[current]=reason
                continue
            if not daily:
                # The default subject must never be picked using later days.
                subjects={t['subject'] for t in f['rows']}
                if focus and focus not in subjects:
                    raise ValueError('纵深对象须在首个有效快照中出现。')
                focus=focus or _subject(f['rows'])
            identities={t['key']:_identity(t) for t in f['rows'] if not t['blocked']}
            available.update((t['subject'],t['domain']) for t in f['rows'] if not t['blocked'])
            entering={t['key']:[rules.generation(t),f['waits'][t['key']]] for t in f['rows']
                      if not daily and t['key'] in f['waits']}
            original=f['params']
            if budget is not None:
                f['params']=dict(original,budget=budget)
            # Default to the first day for direct before/after inspection.
            show=(day==current if day else not daily)
            outcomes={}
            results={}
            for key,track in tracks.items():
                target={} if show else None
                results[key]=track.step(f,focus,identities,entering,target)
                if show:
                    outcomes[key]=target
            if show:
                selected_day=current
                detail=_details(f,outcomes,mode)
            daily.append(dict(day=current,captured=f['captured'],revision=f['revision'],
                       fingerprint=f['fingerprint'],params=f['params'],original_params=original,
                       saved=len(f['selected']),count=len(f['rows']),eligible=len(identities),
                       available=len(available),plans=results))
    if day and not selected_day:
        raise ValueError('这一天没有可用的完整快照。')
    included={v['day'] for v in daily}
    exclusions=[dict(day=d,reason=skipped.get(d,'missing')) for d in dates if d not in included]
    params=dict(start=dates[0],end=dates[-1],subject=focus,budget=budget)
    metrics={k:t.summary(len(available)) for k,t in tracks.items()} if daily else {}
    key=digest([VERSION,params,daily,metrics,exclusions])
    return dict(version=VERSION,fingerprint=key,params=params,subjects=sorted(subjects),plans=PLANS,
                summary=metrics,daily=daily,excluded=exclusions,total=len(dates),
                day=selected_day,mode=mode,rows=detail,available=len(available))


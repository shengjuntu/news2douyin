"""A single, deterministic allocation across planned research and event reviews."""
from collections import Counter, defaultdict
from .wiki_claims import digest

DEFAULTS = dict(budget=20, reserve=40, share=40, cap=60, borrow=1, aging=1)
LANES = {'research':'主动研究','event':'事件复核'}


def settings(**overrides):
    if set(overrides)-DEFAULTS.keys():
        raise ValueError('未知预算选项。')
    p = dict(DEFAULTS,**overrides)
    if any(type(v) is not int for v in p.values()):
        raise ValueError('请填写整数预算、比例和开关。')
    if not 1<=p['budget']<=10000:
        raise ValueError('总预算须在 1 至 10000 点之间。')
    if not 0<=p['reserve']<=100 or not 0<=p['share']<=p['cap']<=100:
        raise ValueError('比例取 0 至 100 的整数，事件常规份额不能高于事件上限。')
    if p['share']+p['reserve']>100:
        raise ValueError('主动保障与事件常规份额合计不能超过 100%。')
    if any(p[k] not in (0,1) for k in ('borrow','aging')):
        raise ValueError('借用和等待补偿只能开启或关闭。')
    return p


def generation(t):
    # Recurring reports do not reset an existing gap's wait. A new review or
    # a new event-only concern must not inherit credit from a resolved version.
    e = t.get('event',{})
    signal = [e.get('channel'),e.get('reference')] if set(t['triggers'])=={'event'} else None
    return digest([t['key'],t['question_id'],t['version'],t['assessed'],t['target'],t['wake'],signal])


def _unique(candidates):
    # v1.5 emits one candidate per slot, with all reasons attached. Also accept
    # separate trigger records if a caller supplies the same task twice.
    unique = {}
    for raw in candidates:
        key = raw['key']
        t = unique.get(key)
        if not t:
            unique[key] = dict(raw)
            continue
        if any(t[k]!=raw[k] for k in ('question_id','version','subject','domain','cost','blocked')):
            raise ValueError('同一研究任务出现不一致的版本或成本，请重新整理。')
        for field in ('triggers','reasons'):
            t[field] = list(dict.fromkeys(t[field]+raw[field]))
        if raw.get('event') and (not t.get('event') or raw['event']['rank']>t['event']['rank']):
            t['event'] = raw['event']
    return list(unique.values())


def _ranked(rows):
    # Within one urgency/priority band give each subject one turn before its
    # second question. Country and domain filters in the UI never rerun this.
    def band(t):
        return ('conflict' not in t['triggers'], -t['effective'], -t['bonus'],
                -t.get('event',{}).get('rank',0), 'review' not in t['triggers'])
    def tie(t):
        return (t['due'] or '9999', t['target'],t['slot_order'],t['cost'],t['subject'],t['domain'],t['key'])
    turns = Counter()
    for t in sorted(rows,key=tie):
        pair = band(t),t['subject']
        turns[pair]+=1
        t['turn'] = turns[pair]
    return sorted(rows,key=lambda t:(band(t),t['turn'],tie(t)))


def _protected(rows, floor, quota, limit):
    """Ranked first fit subject to a feasible long-term minimum.

    A bit i means that i points can be spent on whole remaining tasks.
    If no combination reaches the floor, protect the largest attainable sum.
    Only retain the first limit//cost records of a given cost in this pass.
    """
    if not rows or not floor:
        return [],0
    kept = []
    counts = Counter()
    for t in rows:
        cost = t['cost']
        counts[cost]+=1
        if counts[cost]*cost<=limit:
            kept.append(t)
    mask = (1<<(limit+1))-1
    suffix = [1]*(len(kept)+1)
    for i in range(len(kept)-1,-1,-1):
        reach = suffix[i+1]
        suffix[i] = (reach | (reach<<kept[i]['cost'])) & mask
    reachable = suffix[0]
    goal = min(floor,reachable.bit_length()-1)
    above = reachable>>goal
    smallest = goal+(above & -above).bit_length()-1
    room = max(quota,smallest)
    picked = []
    spent = 0
    for i,t in enumerate(kept):
        if spent>=goal:
            break
        new = spent+t['cost']
        if new>room:
            continue
        tail = suffix[i+1] & ((1<<(room-new+1))-1)
        if tail.bit_length()-1>=max(0,goal-new):
            picked.append(t)
            spent = new
    return picked,goal


def allocate(candidates, previous=None, *, ranker=_ranked, **options):
    p = settings(**options)
    total = p['budget']
    reserve = (total*p['reserve']+99)//100
    nominal = total*p['share']//100
    ceiling = total*p['cap']//100
    quota = {'research':total-nominal, 'event':nominal}
    limit = {'research':total, 'event':ceiling} if p['borrow'] else dict(quota)
    previous = previous or {}
    lanes = defaultdict(list)
    blocked = []
    for t in _unique(candidates):
        if type(t['cost']) is not int or t['cost']<1:
            raise ValueError('研究任务需要正整数成本。')
        lane = 'event' if 'event' in t else 'research'
        old = previous.get(t['key'])
        waits = old[1] if old and old[0]==generation(t) and not t['blocked'] else 0
        bonus = min(5,waits) if p['aging'] else 0
        t.update(lane=lane,dual=lane=='event' and any(r!='event' for r in t['triggers']),
                 waits=waits,bonus=bonus,effective=t['priority']+bonus,order=0,borrowed=0)
        if t['blocked']:
            t.update(status='blocked',why=t['blocked'])
            blocked.append(t)
        else:
            lanes[lane].append(t)
    research,events = (ranker(lanes[k]) for k in LANES)
    protected,possible = _protected(research,reserve,quota['research'],limit['research'])
    used = Counter()
    chosen = []
    def fill(rows,upper,phase):
        for t in rows:
            lane = t['lane']
            if t['order'] or used[lane]+t['cost']>upper:
                continue
            borrowed = max(0,t['cost']-max(0,quota[lane]-used[lane]))
            used[lane]+=t['cost']
            why = phase
            if borrowed:
                other = '事件' if lane=='research' else '主动研究'
                why+=f' · 借用{other} {borrowed} 点'
            t.update(order=len(chosen)+1,borrowed=borrowed,status='selected',why=why)
            chosen.append(t)
    fill(protected,limit['research'],'主动保障')
    fill(research,quota['research'],'主动研究常规份额')
    fill(events,min(limit['event'],total-used['research']),'事件复核')
    if p['borrow']:
        fill(research,total-used['event'],'主动研究补位')
    left = total-sum(used.values())
    waiting = {}
    deferred = []
    for t in research+events:
        if t['order']:
            continue
        lane = t['lane']
        cost = t['cost']
        if cost>limit[lane]:
            why = ('超过总预算' if cost>total else
                   '超过事件上限' if lane=='event' and cost>ceiling else '超过固定份额')
            status = 'limit'
        else:
            status = 'deferred'
            waiting[t['key']] = [generation(t),t['waits']+1]
            if lane=='event' and used[lane]+cost>ceiling:
                why = f"事件上限 {ceiling} 点，已用 {used[lane]} 点"
            elif not p['borrow'] and used[lane]+cost>quota[lane]:
                why = f"固定份额还剩 {quota[lane]-used[lane]} 点"
            else:
                why = f'总预算还剩 {left} 点'
        t.update(why=f'{why}，本题需 {cost} 点',status=status)
        deferred.append(t)
    rows = chosen+deferred+sorted(blocked,key=lambda t:t['key'])
    split = {}
    for lane in LANES:
        split[lane] = dict(quota=quota[lane],used=used[lane],borrowed=max(0,used[lane]-quota[lane]),
                           demand=sum(t['cost'] for t in lanes[lane]),
                           selected=sum(t['lane']==lane for t in chosen),eligible=len(lanes[lane]))
    stats = dict(total=total,used=total-left,remaining=left,floor=reserve,feasible=possible,cap=ceiling,
                 selected=len(chosen),deferred=len(deferred),blocked=len(blocked),count=len(rows),
                 dual=sum(t['dual'] for t in rows),dual_selected=sum(t['dual'] for t in chosen),
                 compensated=sum(t['bonus']>0 for t in chosen),pending=len(waiting),**split)
    return dict(params=p,stats=stats,rows=rows,pending=waiting)

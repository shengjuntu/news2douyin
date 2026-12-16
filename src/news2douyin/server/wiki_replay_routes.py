"""Read-only HTTP views of the exact same historical comparison."""
import csv
from io import StringIO
from urllib.parse import urlencode

from fastapi import Depends, HTTPException, Query
from fastapi.responses import JSONResponse, Response

from . import wiki_replay as replay, wiki_goals as goals

ROOT=replay.ROOT
SIZE=15


def _options(start:str=Query('',max_length=10),end:str=Query('',max_length=10),
             subject:str=Query('',max_length=80),day:str=Query('',max_length=10),
             mode:str=Query('mixed',max_length=16),budget:str=Query('',pattern=r'^[0-9]{0,5}$')):
    return dict(start=start,end=end,subject=subject,day=day,mode=mode,budget=int(budget) if budget else None)


def _csv(r):
    # All text cells are controlled labels or validated dates, never untrusted Wiki text.
    stream=StringIO(newline='')
    writer=csv.writer(stream)
    writer.writerow(['日期','调度安排','额度规则','预算','入选题次','估算成本','主动点数','事件点数','借用点数',
                     '重复题次','需复核题次','累计覆盖单元','累计可排单元','新增覆盖','剩余积压','最长积压天数',
                     '入选顺序摘要','快照校验值','报告校验值'])
    for row in r['daily']:
        for name,plan in replay.PLANS.items():
            t=row['plans'][name]
            writer.writerow([row['day'],replay.MODES[plan['mode']],replay.POLICIES[plan['policy']],
                t['budget'],t['selected'],t['cost'],t['research'],t['event'],t['borrowed'],t['repeats'],
                t['reviews'],t['coverage'],row['available'],t['added'],t['backlog'],t['oldest'],
                t['choice_hash'],row['fingerprint'],r['fingerprint']])
    return stream.getvalue().encode('utf-8-sig')


def register(app,core,render):
    def read(options):
        try:
            return replay.report(core,**options)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc

    @app.get('/api'+ROOT)
    def export(options:dict=Depends(_options),format:str=Query('json',pattern='^(json|csv)$')):
        data=read(options)
        out=JSONResponse(data) if format=='json' else Response(_csv(data),media_type='text/csv')
        out.headers['Cache-Control']='private, no-store'
        out.headers['Content-Disposition']='attachment; filename="research-replay-'+data['fingerprint'][:12]+'.'+format+'"'
        return out

    @app.get(ROOT,include_in_schema=False)
    def show(options:dict=Depends(_options),offset:int=Query(0,ge=0),changed:int=Query(0,ge=0,le=1)):
        try:
            data=read(options)
        except HTTPException as error:
            result=render('wiki_replay.html',active='wiki',base=ROOT,error=error.detail,r=None,
                          today=goals.local_day().isoformat(),options=options)
            result.status_code=422
            result.headers['Cache-Control']='private, no-store'
            return result
        params={k:v for k,v in data['params'].items() if v is not None}
        params.update(day=data['day'],mode=data['mode'])
        def link(anchor='results',**changes):
            return ROOT+'?'+urlencode(dict(params,**changes))+'#'+anchor
        rows=[t for t in data['rows'] if not changed or t['change']!='same']
        if offset>=len(rows):
            offset=0
        mode=data['mode']
        focus=next((x for x in data['daily'] if x['day']==data['day']),None)
        response=render('wiki_replay.html',active='wiki',base=ROOT,r=data,query=urlencode(params),
                    today=goals.local_day().isoformat(),modes=replay.MODES,policies=replay.POLICIES,
                    skips=replay.SKIPS,link=link,mode=mode,focus=focus,page=rows[offset:offset+SIZE],
                    count=len(rows),offset=offset,size=SIZE,changed=changed,options=options,
                    demo=getattr(app.state,'wiki_replay_demo',False))
        response.headers['Cache-Control']='private, no-store'
        return response


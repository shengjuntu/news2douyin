"""Read the final assistant message of precisely one RunDesk run. No model calls."""
import json
from urllib.parse import urlsplit

from pydantic import Field,model_validator,ValidationError

from . import wiki_dispatch_remote as rd
from .wiki_core import metadata,clean
from .wiki_mcp import Args


class Finding(Args):
    entity:str=Field(min_length=1,max_length=140)
    qualifier:str=Field(min_length=1,max_length=140)
    predicate:str=Field(min_length=1,max_length=140)
    scope:str=Field(min_length=1,max_length=180)
    value:str=Field(min_length=1,max_length=500)
    kind:str=Field(pattern='^(fact|inference)$')
    reason:str=Field(min_length=1,max_length=1500)
    quote:str=Field(min_length=1,max_length=2000)
    source:str=Field(default='',max_length=300)
    position:str=Field(default='',max_length=300)
    url:str=Field(default='',max_length=2048)
    version:int=Field(default=0,ge=0,le=2147483647)
    start:int|None=Field(default=None,ge=0,le=2097152)

    @model_validator(mode='after')
    def coherent(self):
        for k in ('entity','qualifier','predicate','scope','value'):
            if not clean(getattr(self,k)):
                raise ValueError('主张字段不可为空。')
        if any(not t.strip() or '\x00' in t for t in (self.quote,self.reason)) or '\r' in self.quote:
            raise ValueError('请核对引文和说明，换行使用 LF。')
        if self.version:
            if self.url or self.source or self.position:
                raise ValueError('已有 Wiki 版本只填版本号与原文位置。')
        else:
            if not self.url or not self.position.strip() or self.start is not None:
                raise ValueError('外部引文须注明出处链接和日期或页码。')
            metadata(dict(sources=[dict(name=self.source,url=self.url,position=self.position)]))
            u=urlsplit(self.url)
            if u.username is not None or any(c.isspace() for c in self.url) or u.port==0:
                raise ValueError('请核对来源链接。')
        return self


class Report(Args):
    summary:str=Field(min_length=1,max_length=5000)
    findings:list[Finding]=Field(default_factory=list,max_length=15)
    unresolved:str=Field(default='',max_length=1000)

    @model_validator(mode='after')
    def coherent(self):
        if not self.summary.strip() or '\x00' in self.summary+self.unresolved:
            raise ValueError('请提供有效摘要。')
        if not self.findings and not self.unresolved.strip():
            raise ValueError('无证据时请说明哪些问题仍未解决。')
        if len(set(f.model_dump_json() for f in self.findings))!=len(self.findings):
            raise ValueError('同一份报告含有重复证据。')
        return self


def decode(text):
    raw=text.strip()
    if raw.startswith('```json\n') and raw.endswith('\n```'):
        raw=raw[8:-4]
    try:
        return Report.model_validate_json(raw)
    except ValidationError:
        # Legacy free text is useful, but cannot become a citation by inference.
        if not raw or len(raw)>5000 or '\x00' in raw or raw.startswith(('{','[','```')):
            raise ValueError('回复未通过结构校验，请整理为规范 JSON 后回传。') from None
        return Report(summary=raw,unresolved='仅收到文字备忘录，需补充可核对的逐字引文。')


def read_run(client,j):
    if not j['run'] or j['session'] in ('','.','..'):
        raise ValueError('未取得运行编号，请通过回传接口提交经核对的报告。')
    if rd.require_v1(client).get('demo') is not (j['mode']=='sandbox'):
        raise ValueError('运行模式不一致。')
    remote=rd.checked(client.request('GET','/tasks/'+j['remote']),j)
    if remote['state']!='completed' or remote['run']!=j['run']:
        raise ValueError('任务或运行编号不匹配。')
    path='/sessions/'+j['session']+'/events'
    cursor=0
    active=False
    replies={}
    usage={}
    final=None
    for _ in range(80):
        events=client.request('GET',path,params={'after':cursor,'limit':250})
        if not events:
            break
        for e in events:
            if e['sessionId']!=j['session'] or type(e['id']) is not int or e['id']<=cursor:
                raise ValueError('会话或事件顺序有误。')
            cursor=e['id']
            method=e.get('method')
            if method=='run/input' and e.get('direction')=='internal':
                data=e['data']
                if active:
                    raise ValueError('原运行没有结束记录。')
                active=data.get('runId')==j['run']
                if active and data.get('taskId')!=j['remote']:
                    raise ValueError('会话不属于当前任务。')
                continue
            if not active:
                continue
            if method=='run/state' and e.get('direction')=='internal':
                data=e['data']
                if data.get('runId')!=j['run']:
                    raise ValueError('运行标识不一致。')
                if data.get('status')=='completed':
                    if not final:
                        raise ValueError('无可定位的最终回复，可使用结构化回传。')
                    turn,eid,text=final
                    return decode(text),dict(event=eid,turn=turn,tokens=usage.get(turn))
                continue
            if e.get('direction')!='in' or method not in ('item/completed','thread/tokenUsage/updated','turn/completed'):
                continue
            params=e['data']['params']
            turn=params.get('turnId') or params.get('turn',{}).get('id')
            if not turn or not rd.ID.fullmatch(turn):
                continue
            if method=='item/completed':
                item=params['item']
                if item.get('type')=='agentMessage' and item.get('phase') in (None,'','final_answer'):
                    replies[turn]=(turn,cursor,item['text'])
            elif method=='turn/completed':
                info=params['turn']
                if info.get('id')!=turn or info.get('status')!='completed':
                    raise ValueError('回复所在轮次未确认完成。')
                final=replies.get(turn)
            else:
                # A session total is not an invoice, nor necessarily a per-task total.
                last=params.get('tokenUsage',{}).get('last',{}).get('totalTokens')
                if type(last) is int and 0<=last<10**12:
                    usage[turn]=last
    raise ValueError('未找到完整的运行边界，或已达两万条事件的读取上限。可改用结构化回传。')


def fetch(service,j):
    target,binding=service._destination()
    if binding!=j['binding']:
        raise ValueError('请先恢复原派发绑定。')
    try:
        return read_run(service.client_factory(target),j)
    except (rd.RemoteError,TypeError,KeyError,AttributeError,RecursionError,OverflowError):
        raise ValueError('RunDesk 结果读取失败。请检查会话权限、网络与事件格式。') from None

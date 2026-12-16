"""Validate the entire plan before committing report.md, the service's ready signal."""
from __future__ import annotations

from collections import Counter
import json

from ..server.wiki_core import clean, metadata
from ..server.wiki_inbox import atomic_json, atomic_text
from ..server.wiki_pages import checked, MAX_BYTES
from .jobs import exists
from .planner import mismatches


def validate(job,data,plan,mode):
    if (not isinstance(plan,dict) or set(plan)!={'job_id','changes','summary'} or plan['job_id']!=job.id
            or not isinstance(plan['summary'],str) or not plan['summary'].strip() or len(plan['summary'])>8000
            or not isinstance(plan['changes'],list) or len(plan['changes'])>200):
        raise ValueError('计划需要匹配的 job_id、非空 summary 和最多 200 页的 changes。')
    evidence = {c['id']:c for c in data['evidence']}
    if not evidence:
        raise ValueError('没有可读证据，请用 extend 补充插件片段或中止任务。')
    prior = {d['path']:d for d in data['decisions']}
    used = set()
    paths = set()
    total = 0
    drafts = {}
    manifest = dict(job_id=job.id,changes=[])
    for change in plan['changes']:
        if not isinstance(change,dict) or set(change)-{'path','body','evidence','reason','relations'}:
            raise ValueError('页面计划含未知字段。')
        path,body,ids = change.get('path'),change.get('body'),change.get('evidence')
        target = checked(job.root/'wiki',path,allow_missing=True)
        if path.casefold() in paths:
            raise ValueError('同一页不能提交两次。')
        paths.add(path.casefold())
        if not isinstance(body,str) or not body.strip('\ufeff \t\r\n') or '\x00' in body:
            raise ValueError('请提交完整 Markdown 正文。')
        size = len(body.encode())
        total += size
        if size>MAX_BYTES or total>32*1024**2:
            raise ValueError('超出单页或批次字节限制。')
        if not isinstance(ids,list) or not 1<=len(ids)<=100 or any(
                not isinstance(i,str) or i not in evidence for i in ids):
            raise ValueError('需要 1 至 100 个本批存在的证据编号。')
        refs = [evidence[i] for i in dict.fromkeys(ids)]
        used.update(ids)
        sources = [dict(name=c['name'],position=c['position']) for c in refs]
        info = metadata(dict(sources=sources,relations=change.get('relations',[])))
        old = data['wiki'].get(path)
        reason = clean(change.get('reason',''),1200)
        if not reason:
            reason = clean(' '.join(mismatches(refs)).replace('|','｜')[:1000],1200)
        if not reason and path in prior and prior[path]['state'] in ('kept','edited','accepted'):
            reason = '上次经过人工裁决，请对照当时的决定。'
        if not reason and (old or exists(target)):
            reason = '现有页面有内容，请检查人工记录及出处是否保留。'
        if not reason and data['omitted_pages']:
            reason = '有相关页面未读入，请确认是否已存在相同主题。'
        if not reason and data['removed']:
            reason = '本批有原始资料移除，请核实引用是否仍有效。'
        referenced_names = {c['name'] for c in refs}
        if not reason and any(f['warning'] for f in data['files'] if f['name'] in referenced_names):
            reason = '引用的文件只读到部分内容，请核对原件。'
        if not reason and mode!='local':
            reason = '请核对 Agent 的归纳、出处和口径。'
        entry = dict(path=path,base=old['base'] if old else '',reason=reason,**info)
        manifest['changes'].append(entry)
        drafts[path] = body
    for p in paths:
        if any('/'.join(p.split('/')[:i]) in paths for i in range(1,len(p.split('/')))):
            raise ValueError('草稿文件与其上级目录重名。')
    if len(json.dumps(manifest,ensure_ascii=False,indent=2).encode())>512000:
        raise ValueError('清单过长，请分批整理。')
    return drafts,manifest,used


def reports(data,plan,manifest,mode,groups,used):
    counts = Counter(f['delta'] for f in data['files'])
    problems = [f for f in data['files'] if f['warning']]
    reused = sum(bool(f.get('reused')) for f in data['files'])
    name = {'local':'本地规则','agent':'外部 Agent','model':'模型归纳'}[mode]
    review = sum(bool(c['reason']) for c in manifest['changes'])
    result = dict(job_id=data['job_id'],mode=mode,groups=groups,
                  files=data['files'],removed=data['removed'],skipped=data['skipped'],
                  counts=dict(counts),reused=reused,summary=plan['summary'],review=review,
                  citations={c['path']:c['evidence'] for c in plan['changes']},
                  evidence_count=len(data['evidence']),cited_count=len(used))
    lines = [f"{name} · {len(data['files'])} 个文件 · {len(data['evidence'])} 条证据 · {len(plan['changes'])} 页提案",
             f"新增 {counts['新增']}　修改 {counts['修改']}　未变 {counts['未变']}　移除 {len(data['removed'])}　复用 {reused}",
             '',plan['summary'].strip()]
    if data['decisions']:
        lines.append('已带入历史处置记录 '+str(len(data['decisions']))+' 条。')
    if not manifest['changes']:
        lines.append('本次未提交页面，正式 Wiki 保持原状。')
    elif len(used)<len(data['evidence']):
        lines.append(f"本批草稿引用了 {len(used)} 条证据，其余片段未在本批引用。")
    if review:
        lines += ['',f'提交时有 {review} 页需要核对']
        lines.extend('• '+c['path']+'　'+c['reason'] for c in manifest['changes'] if c['reason'])
    notes = [f['name']+'　'+f['warning'] for f in problems]
    notes.extend(f+'　已移除，保留原页' for f in data['removed'])
    if data['skipped']:
        notes.append(f"忽略 {data['skipped']} 个链接或特殊项")
    if data['omitted_pages']:
        notes.append(f"{data['omitted_pages']} 个相关或不可读的 Wiki 页面未纳入上下文")
    if notes:
        lines += ['','资料缺口']+['• '+note for note in notes[:25]]
        if len(notes)>25:
            lines.append('完整清单见 agent-report.json。')
    text = '\n'.join(lines)+'\n'
    if len(text.encode())>512000:
        raise ValueError('报告过长，请分批提交。')
    return result,text


def deliver(job, plan, *, mode='agent',groups=None):
    with job.writing():
        data = job.context()
        stamp = job.check()
        drafts,manifest,used = validate(job,data,plan,mode)
        result,text = reports(data,plan,manifest,mode,groups or {},used)
        folder = job.folder
        if exists(folder/'proposals.json') or exists(folder/'unchanged.json'):
            raise ValueError('已有未完成的清单，请先核对。')
        for path,body in drafts.items():
            dest = checked(folder/'drafts',path,new=True,parents=True)
            atomic_text(dest,body)
        if stamp!=job.check():
            raise ValueError('交付前资料发生变化。')
        job.available()
        atomic_json(folder/'agent-report.json',result)
        if drafts:
            atomic_json(folder/'proposals.json',manifest)
        else:
            atomic_json(folder/'unchanged.json',dict(job_id=job.id,revision=data['revision'],changes=[]))
            atomic_text(folder/'summary.md','# Wiki 导入结果 · 无变更\n\n'+text)
        atomic_text(folder/'report.md',text)
        return dict(job_id=job.id,pages=len(drafts),review=result['review'],warnings=sum(
            bool(f['warning']) for f in data['files']))

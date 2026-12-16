"""Opt-in command line worker. Only consumes submitted Wiki jobs."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time

from ..server.wiki_inbox import atomic_text
from .delivery import deliver
from .jobs import Busy, Job, queue, read
from .planner import local_plan, model_plan


def message(exc):
    if type(exc) is ValueError or isinstance(exc, Busy):
        return str(exc)[:4000]
    return '任务无法处理，请检查文件、共享目录权限和格式。错误类型 '+type(exc).__name__


def fail(job,exc):
    with job.writing():
        atomic_text(job.folder/'error.md', message(exc)+'\n请修正后从收件箱重试。\n')


def run(job, *, assigned=False,resume=False,model=None,endpoint=None,prepare=False):
    job.claim(assigned=assigned,resume=resume)
    try:
        data = job.prepare(allow_empty=prepare)
        if prepare:
            return dict(job_id=job.id,context=str(job.folder/'context.json'),
                        evidence=len(data['evidence']),pages=len(data['wiki']))
        if model or endpoint:
            if not (model and endpoint):
                raise ValueError('必须同时指定模型和端点。')
            return deliver(job,model_plan(data,endpoint,model),mode='model')
        plan,groups = local_plan(data)
        return deliver(job,plan,mode='local',groups=groups)
    except Busy:
        raise
    except Exception as exc:
        fail(job,exc)
        raise


def parser():
    p = argparse.ArgumentParser(description='独立处理 News2Douyin 收件箱中已提交的任务')
    p.add_argument('action',choices=['once','watch','prepare','deliver','extend','abort','guide'])
    p.add_argument('--root',type=Path,help='共享数据根目录，内含 wiki-inbox 和 wiki-jobs')
    p.add_argument('--job',help='明确指定的 32 位任务号，RunDesk 任务必须指定')
    p.add_argument('--plan',type=Path,help='外部 Agent 的 JSON 计划或插件片段')
    p.add_argument('--interval',type=float,default=5,help='轮询间隔，单位为秒')
    p.add_argument('--resume',action='store_true',help='已确认旧进程退出后恢复指定任务')
    p.add_argument('--model',help='启用 Chat Completions 模型')
    p.add_argument('--endpoint',help='完整地址。指定后会把证据和相关 Wiki 文本发给此服务')
    return p


def emit(data):
    print(json.dumps(data,ensure_ascii=False),flush=True)


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    if args.action=='guide':
        print(Path(__file__).with_name('SKILL.md').read_text(encoding='utf-8'))
        return 0
    if not args.root or args.action in ('prepare','deliver','extend','abort') and not args.job:
        p.error('请指定共享根目录，分步操作还需指定任务号。')
    if args.action=='watch' and args.job or args.resume and (not args.job or args.action not in ('once','prepare')):
        p.error('轮询不指定任务，恢复仅用于指定任务的 once 或 prepare。')
    if (args.action in ('deliver','extend'))!=bool(args.plan):
        p.error('仅 deliver 或 extend 需要 --plan。')
    if bool(args.model)!=bool(args.endpoint) or args.model and args.action not in ('once','watch'):
        p.error('仅 once / watch 支持模型，请同时提供 --model 和 --endpoint。')
    if not 1<=args.interval<=3600:
        p.error('轮询间隔应在 1 至 3600 秒之间。')
    try:
        while True:
            jobs = [Job(args.root,args.job)] if args.job else queue(args.root)
            found = False
            for job in jobs:
                try:
                    if args.action=='deliver':
                        result = deliver(job,read(args.plan,36*1024**2))
                    elif args.action=='extend':
                        result = job.extend(read(args.plan))
                    elif args.action=='abort':
                        fail(job,ValueError('操作人已中止本次整理。'))
                        result = dict(job_id=job.id,aborted=True)
                    else:
                        result = run(job,assigned=bool(args.job),resume=args.resume,
                                     model=args.model,endpoint=args.endpoint,prepare=args.action=='prepare')
                    emit(result)
                except Busy:
                    if args.job:
                        raise
                    continue
                except Exception as exc:
                    if args.action!='watch':
                        raise
                    emit(dict(job_id=job.id,error=message(exc)))
                found = True
                if args.action!='watch':
                    return 0
            if args.action!='watch':
                if not found:
                    emit(dict(status='idle'))
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(message(exc),file=sys.stderr)
        return 1


if __name__=='__main__':
    sys.exit(main())

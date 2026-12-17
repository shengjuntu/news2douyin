"""Launch a private RunDesk -demo process and exercise the real MCP transport.

Requires a trusted local RunDesk executable and the optional MCP Python SDK.
No external address, model or existing RunDesk data directory is used.
"""
import argparse
import asyncio
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import socket
import subprocess
from tempfile import TemporaryDirectory
import threading
import time

import requests
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from importlib.metadata import version
if int(version('mcp').split('.')[0])>=2:
    import httpx2 as httpx
else:
    import httpx

from wiki_inbox_preview import dispatch_demo
from news2douyin.server import wiki_dispatch_remote as rd
from news2douyin.server.wiki_dispatch import MCP


def address():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        return '127.0.0.1:'+str(sock.getsockname()[1])


@contextmanager
def sandbox(binary,folder):
    addr=address()
    token=secrets.token_urlsafe(32)
    home=Path(folder)/'rundesk'
    home.mkdir()
    env={k:os.environ[k] for k in ('PATH','SYSTEMROOT','TEMP','TMP') if k in os.environ}
    env.update(RUNDESK_TOKEN=token,HOME=str(home),USERPROFILE=str(home))
    p=subprocess.Popen([str(binary),'-demo','-listen',addr,'-data',str(home)],cwd=home,env=env,
                       stdout=subprocess.DEVNULL)
    try:
        remote=requests.Session()
        remote.trust_env=False
        remote.headers['Authorization']='Bearer '+token
        base='http://'+addr+'/api/v1'
        def api(method,path,**kw):
            r=remote.request(method,base+path,timeout=8,allow_redirects=False,**kw)
            r.raise_for_status()
            return r.json()
        for _ in range(150):
            if p.poll() is not None:
                raise RuntimeError('RunDesk 演示实例启动失败。')
            try:
                meta=api('GET','/meta')
                break
            except requests.ConnectionError:
                time.sleep(.1)
        else:
            raise TimeoutError('演示实例没有就绪。')
        if meta.get('demo') is not True:
            raise RuntimeError('只允许连接 RunDesk -demo。')
        workspace=api('GET','/workspaces')[0]['id']
        config=rd.Config({rd.PREFIX+k:v for k,v in dict(MODE='sandbox',TOKEN=secrets.token_urlsafe(),
            URL=base,RUNDESK_TOKEN=token,WORKSPACE=workspace,INSTANCE='default',CONCURRENCY='1').items()})
        print('RunDesk',meta['version'],'demo',meta['demo'],'MCP',version('mcp'))
        yield api,config
    finally:
        p.terminate()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


async def verify(base,config,api):
    def pause(value):
        q=api('GET','/queue')
        assert api('PUT','/queue',json=dict(q,paused=value))['paused']==value

    pause(True)
    async with httpx.AsyncClient(headers={'Authorization':'Bearer '+config.controller},timeout=30,
                                 trust_env=False,follow_redirects=False) as http:
        async with streamable_http_client(base+MCP,http_client=http) as (read,write,*_):
            async with ClientSession(read,write) as session:
                hello=await session.initialize()
                assert hello.model_dump(by_alias=True)['serverInfo']['name']=='news2douyin-wiki-dispatch'
                tools=await session.list_tools()
                assert len(tools.tools)==5
                async def call(name,err=False,**args):
                    result=await session.call_tool('wiki_dispatch_'+name,args)
                    if err:
                        assert result.model_dump(by_alias=True)['isError']
                        return
                    assert not result.model_dump(by_alias=True)['isError'],result.content
                    return result.model_dump(by_alias=True)['structuredContent']
                listed=await call('list')
                first,second=[x['id'] for x in listed['items']]
                sent=await call('claim',task_id=first)
                assert sent['state']=='queued',sent['note']
                assert (await call('claim',task_id=first))['remote']==sent['remote']
                await call('claim',err=True,task_id=second)
                assert len(api('GET','/tasks')['items'])==1
                stopped=await call('cancel',task_id=first,attempt=1)
                assert stopped['state']=='canceled'
                sent=await call('claim',task_id=second)
                assert sent['state']=='queued'
                pause(False)
                for _ in range(120):
                    await asyncio.sleep(.35)
                    sent=await call('sync',task_id=second,attempt=1)
                    if sent['state'] in ('completed','failed','interrupted','unconfirmed'):
                        break
                assert sent['state']=='completed',sent['state']
                assert (await call('list'))['active']==0
                assert len(api('GET','/tasks')['items'])==2
                print('5 tools · 2 approved · duplicate suppressed · concurrent claim blocked · 1 canceled · 1 completed')


        async with streamable_http_client(base+'/mcp/wiki-feedback',http_client=http) as (read,write,*_):
            async with ClientSession(read,write) as session:
                await session.initialize()
                assert len((await session.list_tools()).tools)==4

                async def feedback(name,**args):
                    reply=await session.call_tool('wiki_feedback_'+name,args)
                    data=reply.model_dump(by_alias=True)
                    assert not data['isError'],reply.content
                    return data['structuredContent']

                assert (await feedback('list',state='missing'))['total']==1
                row=await feedback('collect',task_id=second,attempt=1)
                assert row['state']=='pending' and not row['review_id']
                assert row==await feedback('collect',task_id=second,attempt=1)
                bill=dict(task_id=second,attempt=1,currency='CNY',amount='0.012345',receipt='SIMULATED-1')
                assert not (await feedback('cost',**bill))['duplicate']
                assert (await feedback('cost',**bill))['duplicate']
                assert (await feedback('list'))['costs']['CNY']==dict(total='0.012345',count=1)
                print('4 feedback tools · final run reply received once · one simulated charge · awaiting human review')



def check(binary):
    with TemporaryDirectory(prefix='n2d-dispatch-') as folder,sandbox(binary,folder) as (api,config):
        app=dispatch_demo(Path(folder)/'n2d',config)
        dispatcher=app.state.wiki_dispatch
        b=dispatcher.board()
        dispatcher.approve(b['day'],b['revision'],b['token'],b['binding'],[x['key'] for x in b['choices'][:2]])
        port=int(address().split(':')[1])
        server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='warning'))
        thread=threading.Thread(target=server.run,daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            asyncio.run(verify('http://127.0.0.1:'+str(port),config,api))
        finally:
            server.should_exit=True
            thread.join(timeout=8)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--rundesk',required=True,type=Path,help='RunDesk 可执行文件路径，脚本只启动本机 -demo')
    check(parser.parse_args().rundesk.resolve(strict=True))


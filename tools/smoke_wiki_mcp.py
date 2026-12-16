"""Read-only connection check using the optional Python MCP SDK.

Run from a client environment with mcp>=1.30,<2 and an appropriate token
in the environment. This script never submits or approves a change.
"""
import argparse
import asyncio
import os
import sys
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def check(url, token, want_proposals):
    target=urlsplit(url)
    if target.scheme not in ('http','https') or not target.hostname or target.username or target.password or target.query or target.fragment:
        raise ValueError('请填写不含凭据、参数和片段的 MCP 地址。')
    async with httpx.AsyncClient(headers={'Authorization':'Bearer '+token},timeout=30,follow_redirects=False) as client:
        async with streamable_http_client(url,http_client=client) as (read,write,_):
            async with ClientSession(read,write) as session:
                hello=await session.initialize()
                if hello.serverInfo.name!='news2douyin-wiki':
                    raise RuntimeError('连接的服务不是 News2Douyin Wiki。')
                names={t.name for t in (await session.list_tools()).tools}
                if ('wiki_propose' in names)!=want_proposals:
                    raise RuntimeError('工具权限与选择的角色不符。')
                result=await session.call_tool('wiki_search',{'limit':1})
                if result.isError or not result.structuredContent:
                    raise RuntimeError('Wiki 搜索未成功。')
                print(f'{hello.serverInfo.name} {hello.serverInfo.version}  MCP {hello.protocolVersion}')
                print('工具数',len(names),'页面数',result.structuredContent['total'],'可提交草稿',want_proposals)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='只读检查 Wiki MCP 握手、工具目录和检索权限。')
    parser.add_argument('url')
    parser.add_argument('--propose-role',action='store_true',help='检查提案令牌的工具权限，不提交内容。')
    args=parser.parse_args()
    variable='NEWS2DOUYIN_WIKI_MCP_PROPOSE_TOKEN' if args.propose_role else 'NEWS2DOUYIN_WIKI_MCP_TOKEN'
    token=os.environ.get(variable,'').strip()
    if not token:
        sys.exit('当前终端未配置 '+variable)
    try:
        asyncio.run(check(args.url, token, args.propose_role))
    except Exception as exc:
        sys.exit('连接验证失败，请核对服务地址、连接权限和令牌。'+type(exc).__name__)

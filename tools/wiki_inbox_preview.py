"""Run only the Wiki inbox locally. No PostgreSQL or other news workers."""
from contextlib import asynccontextmanager
from pathlib import Path
import argparse
import sys

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src'))
from news2douyin.server.wiki_inbox import register
from news2douyin.server.wiki_pages import register as register_pages
from news2douyin.server.template_filters import local_ts


def build(root):
    @asynccontextmanager
    async def lifespan(app):
        app.state.wiki_inbox.start()
        try:
            yield
        finally:
            app.state.wiki_inbox.stop()

    app = FastAPI(lifespan=lifespan)
    env = Environment(loader=FileSystemLoader(ROOT/'src/news2douyin/server/templates'),
                      autoescape=select_autoescape(['html']))
    env.filters['local_ts'] = local_ts
    def render(template, **context):
        return HTMLResponse(env.get_template(template).render(inbox_only=True, **context))
    register(app, root, render)
    register_pages(app, root, render)

    @app.get('/')
    def home():
        return RedirectResponse('/wiki/inbox')
    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='在本地独立试用 Wiki 收件箱')
    parser.add_argument('--storage-root', default='runs_v7')
    parser.add_argument('--port', type=int, default=18087)
    args = parser.parse_args()
    uvicorn.run(build(args.storage_root), host='127.0.0.1', port=args.port)

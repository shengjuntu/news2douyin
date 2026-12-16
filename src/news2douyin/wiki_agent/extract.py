"""Small, bounded source readers for the optional directory worker."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import stat
from pathlib import Path

from ..server.wiki_inbox import linked

MEDIA = {'.mp4', '.mov', '.mkv', '.mp3', '.wav', '.m4a', '.avi', '.flac', '.webm', '.ogg'}
READABLE = {'.md', '.markdown', '.txt', '.csv', '.tsv', '.json', '.jsonl', '.ndjson',
            '.srt', '.vtt', '.pdf', '.html', '.htm'}
MAX_INPUT = 8 * 1024**2
BUDGET = 32 * 1024**2
MAX_CHUNKS = 800
MAX_TEXT = 120_000
TIME = re.compile(r'((?:\d+:)?\d\d:\d\d[.,]\d+)\s*-->\s*((?:\d+:)?\d\d:\d\d[.,]\d+)')


def files(source):
    queue = [source]
    while queue:
        path = queue.pop()
        st = path.lstat()
        if linked(st):
            continue
        if stat.S_ISDIR(st.st_mode):
            queue.extend(sorted(path.iterdir(), reverse=True))
        elif stat.S_ISREG(st.st_mode):
            yield path, st


def record(row):
    """Recognize a small explicit table schema. Never infer units or periods."""
    if not isinstance(row, dict):
        return {}
    def get(*names):
        for key in names:
            v = row.get(key)
            if isinstance(v, (str, int, float)) and str(v).strip():
                return str(v).strip()
        return ''
    topic = get('主题','主体','topic','subject')
    field = get('指标','属性','field','predicate')
    value = get('数值','值','value','object')
    scope = get('口径','scope')
    if not topic or not field or not value or len(topic)>70 or len(field)>120 or len(value)>400 or len(scope)>120:
        return {}
    if any(c in topic+field+value+scope for c in '\n\r\x00|'):
        return {}
    return dict(topic=topic, field=field, value=value, scope=scope)


def sections(raw, ext):
    if ext == '.pdf':
        try:
            from pypdf import PdfReader
        except ImportError:
            raise ValueError('缺少 PDF 解析器，请安装 research 扩展。') from None
        doc = PdfReader(io.BytesIO(raw))
        if doc.is_encrypted:
            raise ValueError('需要未加密的 PDF。')
        for n, page in enumerate(doc.pages, 1):
            if n>60:
                raise ValueError('只读取前 60 页，请拆分余页。')
            yield f'第 {n} 页', page.extract_text() or '', {}
        return
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeError:
        text = raw.decode('gb18030')
    if '\x00' in text:
        raise ValueError('文本含二进制字符。')
    if ext in {'.html','.htm'}:
        try:
            from bs4 import BeautifulSoup
        except ImportError:
            raise ValueError('缺少 HTML 解析器，请安装 assets 扩展。') from None
        doc = BeautifulSoup(text,'html.parser')
        for tag in doc(['script','style','template','noscript']):
            tag.decompose()
        yield '网页正文', doc.get_text(' ',strip=True), {}
    elif ext in {'.csv','.tsv'}:
        reader = csv.DictReader(io.StringIO(text,newline=''),delimiter=',' if ext=='.csv' else '\t',strict=True)
        headers = reader.fieldnames or []
        if not headers or len(headers)!=len(set(headers)) or any(not h.strip() for h in headers):
            raise ValueError('表头重复或为空。')
        for n, row in enumerate(reader,1):
            if None in row or None in row.values():
                raise ValueError(f'数据第 {n} 条列数异常。')
            yield f'数据第 {n} 条', json.dumps(row,ensure_ascii=False), record(row)
    elif ext == '.json':
        obj = json.loads(text)
        rows = obj if isinstance(obj,list) else [obj]
        for n, row in enumerate(rows):
            yield (f'$[{n}]' if isinstance(obj,list) else '$'), json.dumps(row,ensure_ascii=False), record(row)
    elif ext in {'.jsonl','.ndjson'}:
        for n, line in enumerate(text.splitlines(),1):
            if line.strip():
                yield f'第 {n} 行', line, record(json.loads(line))
    elif ext in {'.srt','.vtt'}:
        for block in re.split(r'\n[ \t]*\n',text.replace('\r\n','\n')):
            match = TIME.search(block)
            if match:
                subtitle = block[match.end():].partition('\n')[2]
                yield match[1]+' – '+match[2], subtitle, {}
    else:
        for n, line in enumerate(io.StringIO(text),1):
            if line.strip():
                yield f'第 {n} 行', line, {}


def extract(source, previous):
    """Hash readable files, reuse identical evidence, keep omissions visible."""
    inventory, chunks = [], []
    left, remaining = BUDGET, MAX_TEXT
    old = {f['name']:f for f in previous.get('files',[])}
    known = {}
    for c in previous.get('evidence',[]):
        if 'plugin' not in c:
            known.setdefault(c['name'],[]).append(c)
    for path, st in files(source):
        if len(inventory)>=2000:
            raise ValueError('单次目录超过 2000 个文件，请按专题拆分。')
        name = path.relative_to(source.parent).as_posix()
        ext = path.suffix.lower()
        info = dict(name=name,size=st.st_size,mtime_ns=st.st_mtime_ns,count=0,warning='',sha256='')
        inventory.append(info)
        before = old.pop(name,{})
        info['delta'] = ('新增' if not before else '未变' if
                         (st.st_size,st.st_mtime_ns)==(before['size'],before['mtime_ns']) else '修改')
        if st.st_nlink!=1 or any(part.startswith('.') for part in Path(name).parts):
            info['warning'] = '略过硬链接或隐藏文件'
        elif len(name)>640 or '|' in name or any(ord(c)<32 for c in name):
            info['warning'] = '文件名无法用作出处'
        elif ext in MEDIA:
            info['warning'] = '未转写影音，请提供同名 SRT 或 VTT'
        elif ext not in READABLE:
            info['warning'] = '格式需另配插件'
        elif st.st_size>min(MAX_INPUT,left):
            info['warning'] = '超出单文件或本批读取额度，请拆分'
        else:
            try:
                with path.open('rb') as stream:
                    raw = stream.read(st.st_size+1)
                if len(raw)!=st.st_size:
                    raise ValueError('文件正在变化。')
                left -= len(raw)
                info['sha256'] = hashlib.sha256(raw).hexdigest()
                if before:
                    info['delta'] = '未变' if before.get('sha256')==info['sha256'] else '修改'
                if info['delta']=='未变' and known.get(name) and not before.get('warning'):
                    records = ((c['position'], c['text'], c['fact']) for c in known[name])
                    info['reused'] = True
                else:
                    records = sections(raw,ext)
                for pos, text, fact in records:
                    text = text.strip()
                    if not text:
                        if ext=='.pdf':
                            info['warning'] = '部分页未提取到正文，请检查是否需要 OCR'
                        continue
                    if '\0' in text:
                        raise ValueError('片段含二进制字符。')
                    for i in range(0,len(text),2400):
                        part = text[i:i+2400]
                        if len(chunks)>=MAX_CHUNKS or len(part)>remaining:
                            raise ValueError('片段或字数达到本批上限，请拆分。')
                        loc = pos if len(text)<=2400 else pos+f' · 片段 {1+i//2400}'
                        key = hashlib.sha256(json.dumps([name,loc,part]).encode()).hexdigest()[:16]
                        chunks.append(dict(id=key,name=name,position=loc,text=part,fact=fact if i==0 else {}))
                        remaining -= len(part)
                        info['count'] += 1
                if not info['count']:
                    info['warning'] = '未读到正文，请检查编码、字幕格式或补 OCR'
            except (UnicodeError, json.JSONDecodeError, csv.Error, OSError, RecursionError):
                info['warning'] = '读取失败，请检查编码、格式和权限'
            except ValueError as exc:
                info['warning'] = str(exc)[:150]
            except Exception:
                if ext!='.pdf':
                    raise
                info['warning'] = 'PDF 无法解析，请导出可读文本'
    captions = {str(Path(f['name']).with_suffix('')):f['name'] for f in inventory
                if Path(f['name']).suffix.lower() in {'.srt','.vtt'} and f['count']}
    for f in inventory:
        p = Path(f['name'])
        if p.suffix.lower() in MEDIA and str(p.with_suffix('')) in captions and f['warning'].startswith('未转写'):
            f['warning'] = '仅使用字幕 '+captions[str(p.with_suffix(''))]+'，未核验影音'
    return dict(files=inventory, evidence=chunks, removed=sorted(old))

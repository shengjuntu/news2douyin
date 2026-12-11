"""Fresh, bounded comparisons of registered official catalogues and individual notices."""
import base64
from contextlib import nullcontext
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
import unicodedata

from ..policy_sources import fetch
from ..policy_sources.registry import SOURCES, notice_source
from ..scheduler.resources import permit


# At most 18 URL/version pairs must fit in RunDesk's 512-character opaque baseline.
_PART = 9
_NO_MATCH = bytes(_PART)
_PREFIX = 'n2d1.'
_RESET = '可在“编辑研究设置”中更改起始核验时间并保存，为同一来源重新取样'


def _clean(text):
    return ' '.join(unicodedata.normalize('NFKC', text).split())


def _resolve(value):
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError('请选择已登记的官方目录或公告网址')
    value = value.strip()
    for source in SOURCES.values():
        if value == source.key:
            return source, source.checked(source.index_url), True
        # Membership in an approved host does not grant permission to use all its paths.
        for address in (source.index, source.index_url):
            try:
                registered = source.checked(address)
            except ValueError:
                continue
            if value in (address, registered):
                return source, registered, True
    source, url = notice_source(value)
    return source, url, False


def validate_watch(source, condition):
    """Return the canonical source URL and literal condition to freeze on the agenda."""
    _, url, _ = _resolve(source)
    if not isinstance(condition, str) or any(unicodedata.category(ch) == 'Cc' for ch in condition):
        raise ValueError('核查条件需为单行关键词或短语')
    condition = _clean(condition)
    if not 1 <= len(condition) <= 100:
        raise ValueError('核查关键词或短语须为 1 至 100 字')
    return url, condition


def _digest(*items):
    data = json.dumps(items, ensure_ascii=False, separators=(',', ':')).encode()
    return sha256(data).digest()


def _encode(scope, rows):
    binary = scope + b''.join(identity + version for identity, version in rows.items())
    return _PREFIX + base64.urlsafe_b64encode(binary).decode('ascii').rstrip('=')


def _decode(token, scope):
    error = '比较基准与当前来源、关键词或版本不一致。' + _RESET
    if not isinstance(token, str) or len(token) > 512 or not token.startswith(_PREFIX):
        raise ValueError(error)
    encoded = token[len(_PREFIX):]
    if not re.fullmatch(r'[0-9a-zA-Z_-]+', encoded) or len(encoded) % 4 == 1:
        raise ValueError(error)
    raw = base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4))
    data = raw[len(scope):]
    width = 2 * _PART
    if (raw[:len(scope)] != scope or not data or len(data) % width
            or len(data) > fetch.INDEX_LIMIT * width):
        raise ValueError(error)
    rows = {data[i:i + _PART]: data[i + _PART:i + width] for i in range(0, len(data), width)}
    if _encode(scope, rows) != token:
        raise ValueError(error)
    return rows


def _read(source, url, catalogue):
    if catalogue:
        entries = fetch.index(source, url=url, strict=True)
        rows = [(entry.url, entry.title) for entry in entries]
        title = f'{source.label}公告目录'
        scope = f'{source.label}当前目录页前 {fetch.INDEX_LIMIT} 个已登记公告入口的标题，本次读取 {len(rows)} 项'
    else:
        notice = fetch.read_notice(source, url, exact=True)
        if len(notice.body) >= fetch.MAX_TEXT or len(notice.title) >= 500:
            raise ValueError('公告标题或正文超出完整核查范围')
        rows = [(url, notice.title + '\n' + notice.body)]
        title = notice.title
        scope = f'{source.label}指定公告的可提取标题与正文（不含附件）'
    return title, scope, rows


def _utc(value):
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('核查时间须包含时区')
    return value.astimezone(timezone.utc)


def check_watch(watch, due_at, *, now=None, engine=None):
    """Return the host check and, on a successful read, a local frozen checked_document.

    The adapter journals this result by action ID and sends only the wire fields.
    A first sample seeds the next comparison. It cannot establish a change or stability.
    """
    clock = now if callable(now) else lambda: now if now is not None else datetime.now(timezone.utc)
    started = _utc(clock())
    result = dict(source=watch.get('source', ''), outcome='unavailable', checkedAt=started.isoformat())
    try:
        url, condition = validate_watch(result['source'], watch.get('condition'))
        source, _, catalogue = _resolve(url)
        due = _utc(datetime.fromisoformat(due_at.replace('Z', '+00:00'))) if isinstance(due_at, str) else None
        if due is None or started < due:
            raise ValueError('尚未到达本次约定的核查时间或缺少有效时间')
        needle = condition.casefold()
        scope_id = _digest('standing-1', url, needle, 'catalogue' if catalogue else 'notice')[:16]
        prior = watch.get('baseline', '')
        before = None if prior == '' else _decode(prior, scope_id)
        reservation = permit(engine, 'policy-' + source.key) if engine is not None else nullcontext(True)
        with reservation as admitted:
            if not admitted:
                raise ValueError('同一来源正在采集或实时网络时隙已满，等待再次核查')
            title, scope, entries = _read(source, url, catalogue)
        finished = _utc(clock())
        if finished < started:
            raise ValueError('核查期间本机时钟倒退，请重试')
        checked = finished.isoformat()
        result['checkedAt'] = checked
        rows, descriptions, changed = {}, [], []
        for address, original in entries:
            key = _digest(address)[:_PART]
            value = _clean(original)
            match = needle in value.casefold()
            version = _digest(value)[:_PART] if match else _NO_MATCH
            rows[key] = version
            descriptions.append(f'{original}\n{address}' if catalogue else original)
            if before is not None:
                old = before.get(key, _NO_MATCH)
                if old != version:
                    label = original if catalogue else title
                    change = '新增或修订匹配项' if match else '同一入口的修订文本已不再匹配'
                    changed.append(f'{change}「{label}」')
        # Require continuity of the visible catalogue before asserting a negative.
        # If the previous head has rolled off entirely, evidence for the interval is missing.
        gap = catalogue and before is not None and (
            next(iter(before)) not in rows or any(key not in rows and old != _NO_MATCH for key, old in before.items()))
        if gap and not changed:
            raise ValueError('上次目录首项或匹配项已移出可见范围，无法确认覆盖。' + _RESET)
        baseline = _encode(scope_id, rows)
        ref = url + '#n2d-standing-v1-' + _digest('record', url, entries).hex()
        document = dict(url=url, title=title, text='\n\n'.join(descriptions), evidenceRef=ref)
        result.update(baseline=baseline, evidenceRef=ref, checked_document=document)
        if before is None:
            result['detail'] = f'首次读取，仅建立比较基准。范围为{scope}。'
            return result
        if not gap:
            result['through'] = checked
        if changed:
            result['outcome'] = 'changed'
            coverage = '部分上次条目已移出，只能确认两次可见快照的差异。' if gap else ''
            result['detail'] = f'{scope}。{coverage}相对上次快照有 {len(changed)} 处变化。{changed[0]}'[:1000]
        else:
            result['outcome'] = 'no_change'
            result['detail'] = f'{scope}。相对上次快照，本次可见条目未见与「{condition}」有关的新增或修订。'
    except (ValueError, UnicodeError, OSError) as exc:
        result['detail'] = str(exc)[:1000] or '官方来源读取失败'
        result['checkedAt'] = _utc(clock()).isoformat()
    return result

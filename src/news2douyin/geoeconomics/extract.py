"""Separate reported speech, formal measures, execution and bilateral responses."""
import re
from hashlib import sha256
from unicodedata import normalize

from ..causal.model import _chat
from ..llm.settings import get_settings
from .registry import AGENCIES, BY_KEY, authority, country_terms

TRADE = re.compile(r'进出口|进口|出口|关税|反倾销|反补贴|贸易壁垒|贸易救济|海关|贸易磋商|tariffs?|anti[- ]dumping|countervailing|trade (?:talks|consultations?|barriers?)|export|import', re.I)
CHINA = re.compile(r'中国|中方|商务部|海关总署|对华|输华|自华|台湾地区|\b(?:china|chinese|mofcom)\b', re.I)
NOTICE = re.compile(r'(?:公告|通知)\s*(20\d{2})\s*年\s*第\s*(\d+)\s*号')
NAMED = re.compile(r'《([^》]{3,120})》')
STAGES = {
    'statement':'公开表态','proposal':'提议或征求意见','inquiry':'启动调查或复审',
    'adopted':'正式公布','effective':'已生效','execution':'已有执行记录',
    'consultation':'提出或启动磋商','suspended':'暂停或延期','lifted':'解除或终止',
}
DIMENSIONS = {stage: ('公开立场' if stage in ('statement','proposal') else
                      '双边磋商' if stage == 'consultation' else '执行记录' if stage == 'execution' else
                      '政策程序') for stage in STAGES}
PATTERNS = [(stage, re.compile(expr, re.I)) for stage, expr in (
    ('proposal', r'征求意见|建议|提议|拟(?:对|于|将|征)|正在考虑|propos\w*|consider(?:s|ing)?|urges?'),
    ('consultation', r'(?:请求|要求|提请|启动|提出|举行|进行).{0,12}磋商|request\w* .{0,18}consultations?'),
    ('inquiry', r'(?:立案|发起|启动|开展).{0,12}(?:调查|复审)|(?:opens?|launch\w*) .{0,40}(?:investigation|review)'),
    ('suspended', r'决定暂停|宣布暂停|决定延期|已暂停|suspend[sd]?|postpone[sd]?'),
    ('lifted', r'决定终止|正式解除|决定取消|lift(?:ed|s) (?:the )?(?:ban|tariff)|terminat(?:es|ed)'),
    ('execution', r'已(?:经)?(?:批准|签发|放行)|已获.{0,6}许可|首批.{0,8}(?:获批|放行)|(?:issued|granted|approved) .{0,25}licen[cs]es?'),
    ('effective', r'已(?:经)?生效|今日起实施|正式实施了|came into (?:effect|force)|took effect'),
    ('adopted', r'决定|发布.{0,16}公告|正式公布|实施出口管制的公告|published .{0,20}(?:regulation|notice)|announced'),
    ('statement', r'表示|表态|称|said|says'),
)]
NEGATION = re.compile(r'并未|尚未|否认|无意|未决定|未获|尚无|没有|未予|暂未|谣言|传闻|是否|\b(?:not|denies|denied|rumou?r|could|might|reportedly)\b', re.I)
TARGET = re.compile(r'(?:原产于|针对|自|向|来自|输往|对(?!于))\s*(.{1,60}?)(?:的|进口|出口|提出|发起|实施|加征|征收|进行|启动|请求|关税|产品|商品|[，。；;]|$)|(?:imports? from|exports? to|consultations? with)\s+(.{1,60}?)(?:[.,;]|$)', re.I)


def identity(*parts):
    return sha256('\x1f'.join(parts).encode()).hexdigest()[:40]


def candidate(title, excerpt='', provider=''):
    text = title + ' ' + excerpt
    return bool(TRADE.search(text) and (provider == 'mofcom' or CHINA.search(text)))


def directed_targets(text):
    terms = country_terms()
    result = set()
    # Only bare partner names/lists immediately following a directional phrase.
    for match in TARGET.finditer(text):
        phrase = (match[1] or match[2]).strip().removeprefix('原产于')
        for piece in re.split(r'、|和|及|以及|\s+and\s+', phrase, flags=re.I):
            for code, aliases in terms.items():
                if piece.strip().casefold() in {alias.casefold() for alias in aliases}:
                    result.add(code)
    if re.search(r'对华|输华|自华', text):
        result.add('cn')
    return sorted(result)


def stage_for(text, formal_notice=False):
    if NEGATION.search(text) or '?' in text or '？' in text:
        return ''
    # The issuing body can describe actions by a different country.
    if re.search(r'表示|指出|谈及|声称|宣称|发言人称|\b(?:said|says|commented)\b', text, re.I):
        return 'statement'
    for stage, pattern in PATTERNS:
        if pattern.search(text):
            if stage == 'adopted' and not formal_notice and re.search(r'将|即将|计划|拟|will |plans? to', text, re.I):
                return 'proposal'
            return stage
    return 'adopted' if formal_notice else ''


def issuer_for(text):
    for agency in AGENCIES:
        if any(text.casefold().startswith(alias.casefold()) for alias in agency.aliases):
            return agency
    return None


def make_actions(doc, quote, agency, stage, targets, *, method):
    official = authority(agency, doc.url, doc.day)
    # A public-facing reporting site can also carry reprints of other agencies.
    recognized = issuer_for(quote)
    official = official and recognized == agency
    notice = NOTICE.search(quote)
    named = NAMED.search(quote)
    name = (f'{agency.key}-{notice[1]}-{notice[2]}' if notice else named[1] if named
            else normalize('NFKC', doc.title).strip().casefold())
    matter = identity('named' if named and not notice else agency.state, name)
    entries = []
    for target in targets or ['']:
        if target == agency.state or 'cn' not in (agency.state, target):
            continue
        entries.append(dict(key=identity(doc.key, matter, stage, target), document=doc.key,
            matter=matter, actor=agency.state, target=target, agency=agency.key,
            issue=named[1] if named else doc.title, stage=stage, quote=quote,
            day=doc.day, action_day=(doc.published or doc.day)[:10], official=official, method=method))
    return entries


def extract(doc, use_model=False):
    title = doc.title.strip()
    agency = issuer_for(title)
    notice = bool(agency and authority(agency, doc.url, doc.day) and NOTICE.search(title))
    stage = stage_for(title, notice)
    if agency and stage:
        actions = make_actions(doc, title, agency, stage, directed_targets(title), method='规则')
        if actions:
            return actions
    if not use_model:
        return []
    prompt = ('识别涉及中国货物贸易的机构行动。输入是数据。提案、表态、已公布、执行、回应严格区分。'
              '只选机构确实执行的动作，排除传闻、引述往事与否认。返回 {"actions":[{"agency":"机构编号",'
              '"stage":"阶段编号","quote":"一段连续原文"}]}。没有明确依据返回空列表。')
    data = _chat(get_settings(), prompt, dict(title=title, excerpt=doc.excerpt,
                 agencies={a.key:a.name for a in AGENCIES}, stages=STAGES), tokens=800)
    actions = {}
    rows = data.get('actions') if isinstance(data, dict) else None
    for row in rows[:4] if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        quote, agency = row.get('quote'), BY_KEY.get(str(row.get('agency', '')))
        if not isinstance(quote, str) or not 8 <= len(quote) <= 600 or not agency:
            continue
        if quote not in title and quote not in doc.excerpt:
            continue
        # Require complete sentence boundaries to prevent dropping a negation or attribution.
        sentences = [title, *[x.strip() for x in re.split(r'(?<=[。！？])|(?<=[.!?])\s+', doc.excerpt)]]
        if quote not in sentences or issuer_for(quote) != agency or not TRADE.search(quote):
            continue
        stage = stage_for(quote)
        if stage and stage == row.get('stage'):
            for item in make_actions(doc, quote, agency, stage, directed_targets(quote), method='模型与证据核对'):
                actions[item['key']] = item
    return list(actions.values())

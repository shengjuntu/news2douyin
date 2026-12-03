"""Readable ranking signals for queries about fighting. These signals do not establish facts."""
from functools import lru_cache
import re

from ..server.countries import directory_context


_FIGHT = re.compile(r'交火|打仗|交战|开战|武装冲突|战争|军事冲突|战斗|'
                    r'\b(?:fought|fighting|war|clash(?:es|ed)?|exchang(?:ed|e) fire|armed conflict)\b', re.I)
_CONTEXT = re.compile(r'停火|谈判|斡旋|否认|辟谣|未(?:发生|交火|交战)|演习|'
                      r'\b(?:cease[ -]?fire|mediati\w*|talks|den(?:y|ies|ied)|no (?:direct )?(?:clash|fight)\w*|drills?)\b', re.I)


@lru_cache(maxsize=1)
def _countries():
    names = {}
    for entry in directory_context()['countries']:
        for name in (entry['zh'], entry['en']):
            names[name.casefold()] = entry['a2'].lower()
    # Long names first, so e.g. South Sudan is not counted again as Sudan.
    alternatives = [re.escape(word) if re.search(r'[\u3400-\u9fff]', word)
                    else r'(?<![a-z])' + re.escape(word) + r'(?![a-z])'
                    for word in sorted(names, key=len, reverse=True)]
    codes = {code: entry['a2'].lower() for entry in directory_context()['countries']
             for code in (entry['a2'], entry['a3'])}
    return names, re.compile('|'.join(alternatives), re.I), codes


def fighting_context(query):
    if not _FIGHT.search(query):
        return None
    names, pattern, codes = _countries()
    countries = {names[m[0].casefold()] for m in pattern.finditer(query)}
    # Only upper-case standalone country codes, so English articles such as “in”
    # or the pronoun “us” cannot introduce actors.
    words = re.findall(r'(?<![A-Za-z])[A-Z]{2,3}(?![A-Za-z])', query)
    countries.update(codes[token] for token in words if token in codes)
    if '俄乌' in query or '乌俄' in query:
        countries.update(('ru', 'ua'))
    return countries


def action_cue(wanted, official, document):
    """Prefer matching structured participants and actions. Preserve all other semantic leads."""
    if wanted is None:
        return 0, 'semantic', ''
    if _CONTEXT.search(document):
        return 0, 'related', '材料含谈判、否认、停火或演习等语境，需核对原文'
    if official and official.event_root_code in ('18', '19'):
        actors = {official.actor1_country_iso2.lower(), official.actor2_country_iso2.lower()} - {''}
        if len(wanted) >= 2 and actors != wanted:
            return 0, 'related', '交战方与问题所列国家尚未对应'
        if wanted and not wanted <= actors:
            return 0, 'related', '参与方资料待核'
        action = '交战' if official.event_root_code == '19' else '袭击'
        detail = '参与方国家编码相符' if len(wanted) == 2 else '具体参与方待核'
        return 1, 'coded_action', f'GDELT 编码为“{action}”，{detail}，需核对原文'
    return 0, 'related', '语义相关，行动与参与方待核'

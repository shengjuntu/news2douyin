"""Build the dated Comtrade country crosswalk from the two official JSON references."""
import argparse
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re


REFERENCE_BASE = 'https://comtradeapi.un.org/files/v1/app/reference/'
REFERENCES = {
    'reporter': ('Reporters.json', 'reporterCode'),
    'partner': ('partnerAreas.json', 'PartnerCode'),
}
# The plain country selector uses the corresponding overall customs area.
# Alternate territories and historical imports remain addressable by their source code.
ALTERNATE_PARTNERS = {('bq', 80), ('fr', 250), ('no', 578), ('ch', 756), ('us', 840)}


def groups_for(raw, key, role):
    groups = {}
    for row in json.loads(raw)['results']:
        code = row[key]
        country = (row.get(key + 'IsoAlpha2') or '').lower()
        if role == 'partner' and code == 412 and not country:
            country = 'xk'
        if row.get('isGroup') or not re.fullmatch('[a-z]{2}', country):
            continue
        if role == 'partner' and (country, code) in ALTERNATE_PARTNERS:
            continue

        since = date.fromisoformat(row['entryEffectiveDate'][:10])
        raw_until = row.get('entryExpiredDate')
        until = date.fromisoformat(raw_until[:10]) if raw_until else None
        if until and until < since:
            raise ValueError(f'{role} {code}: validity window is reversed')
        entry = {'code': code, 'from': since.isoformat(),
                 'to': until.isoformat() if until else None, 'label': row['text']}
        groups.setdefault(country, []).append(entry)
    return {country: sorted(entries, key=lambda item: (item['from'], item['code']))
            for country, entries in sorted(groups.items())}


def build(reference_dir, version):
    result = {'version': f'un-comtrade-areas/{version.isoformat()}', 'sources': {}}
    for role, (filename, field) in REFERENCES.items():
        raw = (reference_dir / filename).read_bytes()
        result['sources'][role] = {'url': REFERENCE_BASE + filename,
                                   'sha256': sha256(raw).hexdigest()}
        result[role] = groups_for(raw, field, role)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reference_dir', type=Path)
    parser.add_argument('--version', type=date.fromisoformat, required=True)
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()

    data = build(options.reference_dir, options.version)
    options.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()

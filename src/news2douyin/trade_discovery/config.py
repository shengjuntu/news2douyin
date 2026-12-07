"""Load and fingerprint the versioned trade discovery scope."""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path

import yaml

from ..geoeconomics.registry import country_terms


MODES = ('new', 'shadow', 'legacy')
MODELS = ('direct_trade_policy', 'third_country_substitution')
DEFAULT_MARKETS = ('de', 'eu', 'gb', 'id', 'in', 'jp', 'kr', 'mx', 'sg', 'us', 'vn')
DEFAULT_PRODUCTS = {
    '稻米': ['non-basmati white rice', 'non basmati white rice', 'white rice', '大米', '白米', '稻米'],
    '钢铁': ['steel', '钢铁', '钢材'],
    '稀土': ['rare earths', 'rare earth', '稀土'],
}


@dataclass(frozen=True)
class Settings:
    mode: str
    revision: str
    origin: str
    markets: tuple[str, ...]
    aliases: tuple[tuple[str, tuple[str, ...]], ...]
    products: tuple[tuple[str, tuple[str, ...]], ...]
    providers: tuple[str, ...]
    models: tuple[str, ...]

    def snapshot(self):
        return {'mode': self.mode, 'revision': self.revision, 'origin': self.origin, 'markets': list(self.markets),
                'aliases': {code: list(aliases) for code, aliases in self.aliases},
                'products': {product: list(aliases) for product, aliases in self.products},
                'providers': list(self.providers), 'models': list(self.models)}

    @property
    def digest(self):
        scope = self.snapshot()
        del scope['mode']
        encoded = json.dumps(scope, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
        return sha256(encoded).hexdigest()


def _values(values, label, *, cap=250):
    if not isinstance(values, (list, tuple)) or len(values) > cap or any(
            not isinstance(value, str) or not 1 <= len(value.strip()) <= 100 for value in values):
        raise ValueError(f'{label} 须为有限长度的字符串列表')
    return tuple(sorted({value.strip() for value in values}, key=lambda value: (value.casefold(), value)))


def _country(value):
    code = value.strip().lower().removeprefix('country:') if isinstance(value, str) else ''
    if code not in country_terms():
        raise ValueError(f'未收录的国家或地区编号 {value!r}')
    return code


def _named_terms(raw, label, *, country=False):
    if not isinstance(raw, dict) or len(raw) > 250:
        raise ValueError(f'{label} 须为编号到别名列表的映射')
    result = {}
    for key, aliases in raw.items():
        if not isinstance(key, str) or not 1 <= len(key.strip()) <= 100:
            raise ValueError(f'{label} 的编号无效')
        label_key = _country(key.strip()) if country else key.strip()
        result[label_key] = tuple(sorted(set(result.get(label_key, ()) + _values(aliases, label, cap=30))))
    return tuple(sorted(result.items()))


def settings_from_mapping(raw, *, mode=None):
    allowed = {'mode', 'revision', 'origin', 'markets', 'aliases', 'products', 'providers', 'models'}
    if not isinstance(raw, dict) or set(raw) - allowed:
        raise ValueError('贸易发现配置含有不支持的字段')
    mode = raw.get('mode', 'shadow') if mode is None else mode
    if mode not in MODES:
        raise ValueError('贸易发现模式须为 new、shadow 或 legacy')
    revision = raw.get('revision', '1')
    if type(revision) is int:
        revision = str(revision)
    if not isinstance(revision, str) or not 1 <= len(revision.strip()) <= 80:
        raise ValueError('贸易发现配置版本无效')
    origin = _country(raw.get('origin', 'cn'))
    markets = tuple(sorted({_country(value) for value in _values(raw.get('markets', DEFAULT_MARKETS), '观察市场')}
                           - {origin}))
    models = _values(raw.get('models', MODELS), '研究模型')
    if set(models) - set(MODELS):
        raise ValueError('贸易发现配置包含未注册的模型')
    return Settings(mode, revision.strip(), origin, markets, _named_terms(raw.get('aliases', {}), '地区别名', country=True),
                    _named_terms(raw.get('products', DEFAULT_PRODUCTS), '产品词表'),
                    tuple(sorted({provider.casefold() for provider in _values(raw.get('providers', ()), '资料来源')})),
                    models)


def load_settings():
    configured = os.getenv('NEWS2DOUYIN_TRADE_DISCOVERY_CONFIG', '').strip()
    mode = os.getenv('NEWS2DOUYIN_TRADE_DISCOVERY_MODE', '').strip() or None
    raw = {}
    if configured:
        try:
            with Path(configured).expanduser().open(encoding='utf-8') as file:
                data = file.read(65537)
            if len(data) > 65536:
                raise ValueError('贸易发现配置过大')
            # Scalar fields are text, including the ISO country code NO.
            raw = yaml.load(data, Loader=yaml.BaseLoader)
        except (OSError, UnicodeError, yaml.YAMLError) as error:
            raise ValueError('无法读取贸易发现配置') from error
    return settings_from_mapping(raw, mode=mode)

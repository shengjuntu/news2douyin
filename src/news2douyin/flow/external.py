"""Immutable source payloads for push adapters (aviation, weather and other observations)."""
import hashlib
import json
from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field as Validate, field_validator
from sqlmodel import Field, SQLModel, select

from ..storage.models import utc_now_iso


ShortId = Annotated[str, Validate(min_length=1, max_length=160, pattern=r'^[A-Za-z0-9._:/-]+$')]


class ObservationInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    source: Annotated[str, Validate(pattern=r'^[a-z][a-z0-9_-]{0,47}$')]
    measurement: Annotated[str, Validate(pattern=r'^[a-z][a-z0-9_-]{0,47}$')]
    subject_id: ShortId
    version: ShortId
    title: Annotated[str, Validate(min_length=1, max_length=500)]
    observed_at: datetime
    published_at: datetime | None = None
    publisher: Annotated[str, Validate(max_length=180)] = ''
    mode: Literal['live', 'history'] = 'live'
    url: Annotated[str, Validate(max_length=2048)] = ''
    data: dict

    @field_validator('observed_at', 'published_at')
    @classmethod
    def require_timezone(cls, value):
        if value is not None and value.utcoffset() is None:
            raise ValueError('时间需要带时区')
        return value.astimezone(timezone.utc) if value is not None else None

    @field_validator('url')
    @classmethod
    def web_url(cls, value):
        from urllib.parse import urlsplit
        if value:
            parts = urlsplit(value)
            if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None
                    or parts.password is not None or any(ord(char) < 32 for char in value)):
                raise ValueError('来源链接须为 HTTP(S) 网址')
        return value


class ExternalObservationPayload(SQLModel, table=True):
    key: str = Field(primary_key=True, max_length=64)
    digest: str
    document: str
    created_at: str


class RevisionConflict(ValueError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _payload_key(source, measurement, subject_id, version):
    identity = [source, measurement, subject_id, version]
    return hashlib.sha256(_json(identity).encode()).hexdigest()


def filter_input_batches(session, observations):
    """Supply verified push data to predicates transiently and only for their candidate observations."""
    if not any(item['kind'] == 'external_observation' for item in observations):
        yield observations
        return
    for start in range(0, len(observations), 100):
        batch = observations[start:start + 100]
        keyed = {}
        for index, item in enumerate(batch):
            if item['kind'] != 'external_observation':
                continue
            attrs = item['attributes']
            # Only the immutable external payload is authoritative for data.
            if 'data' in attrs:
                batch[index] = {**item, 'attributes': {k: v for k, v in attrs.items() if k != 'data'}}
            measurement, separator, subject = item['subject_id'].partition(':')
            if (not item['source'].startswith('external.') or not separator or not subject
                    or measurement != attrs.get('measurement')):
                continue
            identity = (item['source'].removeprefix('external.'), measurement, subject, item['version'])
            key = _payload_key(*identity)
            if item['evidence_ref'] == 'external:' + key:
                keyed[key] = index, identity
        if keyed:
            rows = session.exec(select(ExternalObservationPayload.key, ExternalObservationPayload.document)
                                .where(ExternalObservationPayload.key.in_(keyed)))
            for key, raw in rows:
                try:
                    doc = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                index, identity = keyed[key]
                if (isinstance(doc, dict) and isinstance(doc.get('data'), dict) and
                        tuple(doc.get(k) for k in ('source', 'measurement', 'subject_id', 'version')) == identity):
                    item = batch[index]
                    batch[index] = {**item, 'attributes': {**item['attributes'], 'data': doc['data']}}
        yield batch


def record(session, item: ObservationInput):
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    from .service import publish

    document = item.model_dump(mode='json')
    # Observation time, delivery mode and retransmissions do not change a source's own revision.
    content = {key: value for key, value in document.items() if key not in ('observed_at', 'mode')}
    digest = hashlib.sha256(_json(content).encode()).hexdigest()
    key = _payload_key(item.source, item.measurement, item.subject_id, item.version)
    insert = pg_insert if session.get_bind().dialect.name == 'postgresql' else sqlite_insert
    statement = insert(ExternalObservationPayload).values(
        key=key, digest=digest, document=_json(document), created_at=utc_now_iso()
    ).on_conflict_do_nothing(index_elements=['key']).returning(ExternalObservationPayload.key)
    if session.execute(statement).scalar_one_or_none() is None:
        previous = session.get(ExternalObservationPayload, key)
        if previous.digest != digest:
            raise RevisionConflict('相同对象和版本已有不同内容，请提供新的来源版本')
        return key, False
    publish(session, kind='external_observation', source='external.' + item.source,
            subject_id=item.measurement + ':' + item.subject_id, version=item.version,
            title=item.title, evidence_ref='external:' + key, publisher=item.publisher, url=item.url,
            observed_at=item.observed_at.isoformat(),
            published_at=item.published_at.isoformat() if item.published_at else '',
            mode=item.mode, attributes={'measurement': item.measurement})
    return key, True

"""Shared immutable material consumed by registered research models."""
from dataclasses import dataclass
from hashlib import sha256

from ..dedup.normalize import canonicalize_url


@dataclass(frozen=True)
class Evidence:
    kind: str
    ref_id: str
    version: str
    matter_id: str
    provider: str
    title: str
    body: str
    url: str
    observed_at: str
    published_at: str = ''
    effective_on: str = ''
    sha256: str = ''


def source_matter(url: str) -> str:
    canonical = canonicalize_url(url) or url
    return 'source:' + sha256(canonical.encode()).hexdigest()[:40]

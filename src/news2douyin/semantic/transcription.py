"""Optional, stateless speech-to-text for an explicitly submitted map query."""
import json
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests


MAX_AUDIO_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_BYTES = 64 * 1024
MAX_QUERY_LENGTH = 600
AUDIO_TYPES = {
    'audio/webm': 'webm', 'audio/ogg': 'ogg', 'audio/opus': 'opus',
    'audio/mp4': 'm4a', 'audio/m4a': 'm4a', 'audio/x-m4a': 'm4a',
    'audio/mpeg': 'mp3', 'audio/mp3': 'mp3',
    'audio/wav': 'wav', 'audio/x-wav': 'wav', 'audio/wave': 'wav',
    'audio/flac': 'flac', 'audio/x-flac': 'flac',
}


@dataclass(frozen=True, repr=False)
class Settings:
    url: str
    model: str
    api_key: str


def settings() -> Settings | None:
    url = os.getenv('NEWS2DOUYIN_ASR_TRANSCRIPTIONS_URL', '').strip()
    model = os.getenv('NEWS2DOUYIN_ASR_MODEL', '').strip()
    key = os.getenv('NEWS2DOUYIN_ASR_API_KEY', '').strip()
    if not url or not model or not all(value.isprintable() for value in (url, model)):
        return None
    if key and (not key.isascii() or not key.isprintable()):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname
                or parsed.username is not None or parsed.password is not None or parsed.fragment
                or parsed.port == 0):
            return None
    except ValueError:
        return None
    return Settings(url, model, key)


def configured() -> bool:
    return settings() is not None


class TranscriptionFailed(RuntimeError):
    pass


class UnusableTranscript(ValueError):
    pass


def _require_success(response, **_):
    # Requests may otherwise buffer a redirect body while preparing Response.next.
    if not 200 <= response.status_code < 300:
        response.close()
        raise TranscriptionFailed()


def transcribe(config: Settings, audio: bytes, media_type: str) -> str:
    name = 'query.' + AUDIO_TYPES[media_type]
    headers = {'Authorization': 'Bearer ' + config.api_key} if config.api_key else {}
    try:
        with requests.post(
            config.url,
            data={'model': config.model, 'response_format': 'json'},
            files={'file': (name, audio, media_type)},
            headers=headers,
            allow_redirects=False,
            timeout=(4, 30),
            stream=True,
            hooks={'response': _require_success},
        ) as response:
            body = bytearray()
            for part in response.iter_content(4096):
                if len(body) + len(part) > MAX_RESPONSE_BYTES:
                    raise TranscriptionFailed()
                body.extend(part)
        result = json.loads(body)
    except (requests.RequestException, ValueError, RecursionError):
        raise TranscriptionFailed() from None
    if not isinstance(result, dict) or not isinstance(result.get('text'), str):
        raise TranscriptionFailed()
    text = result['text'].strip()
    if not text:
        raise UnusableTranscript('未识别到可用的语音')
    if len(text) > MAX_QUERY_LENGTH:
        raise UnusableTranscript('转写文字超过 600 字，请提供一段较短的语音')
    try:
        text.encode('utf-8', errors='strict')
    except UnicodeEncodeError:
        raise TranscriptionFailed() from None
    return text

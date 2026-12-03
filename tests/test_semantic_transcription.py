from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.parser import BytesParser
from io import BytesIO
import json
from threading import Event, Lock

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from news2douyin.semantic import transcription
from news2douyin.server.semantic_voice import register_transcription


PATH = '/api/radar/world/semantic/transcribe'
URL = 'https://asr.example.test/v1/audio/transcriptions'


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_ASR_TRANSCRIPTIONS_URL', URL)
    monkeypatch.setenv('NEWS2DOUYIN_ASR_MODEL', 'speech-test')
    monkeypatch.delenv('NEWS2DOUYIN_ASR_API_KEY', raising=False)
    app = FastAPI()
    register_transcription(app)
    with TestClient(app) as browser:
        yield browser


def serve_mock(monkeypatch, *, body, status=200):
    calls = []

    def send(adapter, request, **kwargs):
        calls.append(request)
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = status
        response.raw = BytesIO(body)
        if status == 307:
            response.headers['Location'] = 'https://other.example.test/collect'
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    return calls


def upload(client, content=b'OggS\x00\x01', **headers):
    return client.post(PATH, content=content, headers={'content-type': 'audio/ogg', **headers})


def test_sends_multipart_only_to_explicit_endpoint(client, monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_ASR_API_KEY', 'test-secret-token')
    calls = serve_mock(monkeypatch, body=json.dumps({'text': '  台风影响了哪些港口？  '}).encode())
    assert transcription.configured()
    result = upload(client, origin='http://testserver', **{'content-type': 'audio/ogg;codecs=opus'})
    assert result.status_code == 200
    assert result.json() == {'text': '台风影响了哪些港口？'}
    assert len(calls) == 1
    request = calls[0]
    assert (request.method, request.url) == ('POST', URL)
    assert request.headers.get('authorization') == 'Bearer test-secret-token'
    raw = b'Content-Type: ' + request.headers['Content-Type'].encode() + b'\r\n\r\n' + request.body
    message = BytesParser(policy=policy.default).parsebytes(raw)
    parts = {p.get_param('name', header='content-disposition'): p for p in message.iter_parts()}
    assert parts['model'].get_content() == 'speech-test'
    assert parts['response_format'].get_content() == 'json'
    assert parts['file'].get_filename() == 'query.ogg'
    assert parts['file'].get_payload(decode=True) == b'OggS\x00\x01'


def test_invalid_request_never_sent_upstream(client, monkeypatch):
    calls = serve_mock(monkeypatch, body=b'{}')
    assert upload(client, origin='https://unrelated.site').status_code == 403
    assert upload(client, **{'sec-fetch-site': 'cross-site'}).status_code == 403
    assert upload(client, **{'content-type': 'multipart/form-data'}).status_code == 415
    assert upload(client, content=b'').status_code == 422
    assert upload(client, **{'content-length': '8388609'}).status_code == 413
    monkeypatch.setattr(transcription, 'MAX_AUDIO_BYTES', 4)
    assert upload(client, content=iter([b'ab', b'cde'])).status_code == 413
    monkeypatch.delenv('NEWS2DOUYIN_ASR_MODEL')
    assert not transcription.configured()
    assert upload(client).status_code == 503
    assert not calls


@pytest.mark.parametrize('status,body,expected', [
    (307, b'do-not-leak-upstream-message', 502),
    (403, b'do-not-leak-upstream-message', 502),
    (200, b'not-json', 502),
    (200, b'{}', 502),
    (200, b'\0' * (64 * 1024 + 1), 502),
    (200, b'{"text":"   "}', 422),
    (200, json.dumps({'text': 'a' * 601}).encode(), 422),
])
def test_failed_transcript_never_returns_raw_response(client, monkeypatch, status, body, expected):
    calls = serve_mock(monkeypatch, status=status, body=body)
    result = upload(client)
    assert result.status_code == expected
    assert 'do-not-leak' not in result.text
    assert [row.url for row in calls] == [URL]


def test_two_in_flight_and_recovers(client, monkeypatch):
    both_entered, release = Event(), Event()
    count, lock = [], Lock()

    def transcribe(*args):
        with lock:
            count.append(1)
            if len(count) == 2:
                both_entered.set()
        assert release.wait(5)
        return '测试'

    monkeypatch.setattr(transcription, 'transcribe', transcribe)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(upload, client) for _ in range(2)]
        try:
            assert both_entered.wait(4)
            busy = upload(client)
            assert busy.status_code == 429
            assert busy.headers.get('Retry-After')
        finally:
            release.set()
        assert [f.result(timeout=5).status_code for f in futures] == [200, 200]
        assert upload(client).status_code == 200

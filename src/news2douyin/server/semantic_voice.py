"""Receive bounded audio in memory and relay it only on explicit submission."""
import asyncio
from threading import BoundedSemaphore

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from ..semantic import transcription
from .research import same_origin


async def _read_audio(request: Request) -> bytes:
    audio = bytearray()
    async for part in request.stream():
        if len(audio) + len(part) > transcription.MAX_AUDIO_BYTES:
            raise HTTPException(413, '语音文件超过 8 MiB')
        audio.extend(part)
    if not audio:
        raise HTTPException(422, '请选择一段语音')
    return bytes(audio)


def register_transcription(app):
    slots = BoundedSemaphore(2)

    @app.post('/api/radar/world/semantic/transcribe')
    async def transcribe_upload(request: Request):
        try:
            same_origin(request)
        except ValueError:
            raise HTTPException(403, '跨来源请求被拒绝') from None
        if request.headers.get('sec-fetch-site') == 'cross-site':
            raise HTTPException(403, '跨来源请求被拒绝')
        config = transcription.settings()
        if config is None:
            raise HTTPException(503, '服务器语音转写尚未配置')
        media_type = request.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        if media_type not in transcription.AUDIO_TYPES:
            raise HTTPException(415, '请选择支持的音频格式')
        length = request.headers.get('content-length')
        if length is not None:
            if not length.isascii() or not length.isdecimal():
                raise HTTPException(400, '请求长度无效')
            if len(length) > 16 or int(length) > transcription.MAX_AUDIO_BYTES:
                raise HTTPException(413, '语音文件超过 8 MiB')
        if not slots.acquire(blocking=False):
            raise HTTPException(429, '正在处理其他语音，请稍后重试', headers={'Retry-After': '3'})
        try:
            audio = await asyncio.wait_for(_read_audio(request), timeout=30)
            text = await run_in_threadpool(transcription.transcribe, config, audio, media_type)
        except ClientDisconnect:
            raise HTTPException(400, '语音上传中断') from None
        except asyncio.TimeoutError:
            raise HTTPException(408, '语音上传超时') from None
        except transcription.UnusableTranscript as exc:
            raise HTTPException(422, str(exc)) from None
        except transcription.TranscriptionFailed:
            raise HTTPException(502, '语音转写服务未返回可用结果') from None
        finally:
            slots.release()
        return {'text': text}

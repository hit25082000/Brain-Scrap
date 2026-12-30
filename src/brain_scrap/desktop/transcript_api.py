"""Short-lived transcript requests. Never enqueue a job or write a note."""
import logging
from pathlib import Path
import subprocess
import tempfile
from typing import Literal

import anyio
from .native_host import extension_origin
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
import httpx
from pydantic import BaseModel, Field

from ..models import SourceType, TranscriptResult
from ..scrapers.file_extractor import FileExtractor, MEDIA_EXTENSIONS
from ..transcription.quick import job_transcript, saved_transcript, subtitle_text, video_source, youtube_captions

logger = logging.getLogger(__name__)


class TranscriptRequest(BaseModel):
    url: str = Field(min_length=1, max_length=4096)
    mode: Literal['quick', 'captions', 'audio'] = 'quick'


def local_only(request: Request, response: Response):
    origin = request.headers.get('origin')
    trusted = {str(request.base_url).rstrip('/')}
    if request.method == 'GET':
        trusted.add(extension_origin())
    if (request.url.hostname not in ('localhost', '127.0.0.1')
            or (origin and origin not in trusted)):
        raise HTTPException(403, 'Abra a página local do Brain-Scrap.')
    response.headers['Cache-Control'] = 'no-store'


def transcript_router(pipeline, settings_store, job_store):
    router = APIRouter(prefix='/api', dependencies=[Depends(local_only)])

    def audio(source):
        try:
            result = pipeline.transcribe_audio(source)
        except FileNotFoundError as exc:
            raise HTTPException(503, 'Verifique a instalação do FFmpeg e do yt-dlp.') from exc
        except subprocess.CalledProcessError as exc:
            raise HTTPException(422, 'Não consegui extrair o áudio. Verifique se o vídeo é público e tem som ou use um arquivo local.') from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in (401, 403):
                raise HTTPException(502, 'O provedor recusou o acesso. Confira a chave e o modelo nas configurações.') from exc
            if status == 429:
                raise HTTPException(429, 'O provedor atingiu o limite de uso. Tente novamente mais tarde.') from exc
            raise HTTPException(502, f'Falha no provedor de transcrição (HTTP {status}).') from exc
        except Exception as exc:
            logger.warning('Quick audio transcription unavailable: %s', type(exc).__name__)
            raise HTTPException(502, 'Não foi possível transcrever o áudio. Confira o provedor, o modelo e a chave nas configurações.') from exc
        if not result.text.strip():
            raise HTTPException(422, 'A transcrição veio vazia. Confira se há fala no vídeo.')
        return TranscriptResult(text=result.text.strip(), source='audio', provider_used=result.provider_used)

    @router.get('/jobs/{job_id}/transcript', response_model=TranscriptResult)
    def from_capture(job_id: str):
        result = job_transcript(job_store.get_job(job_id), settings_store.load())
        if not result:
            raise HTTPException(404, 'A transcrição original não está disponível nesta nota. Use Transcrição rápida para consultar o vídeo.')
        return result

    @router.post('/transcript', response_model=TranscriptResult)
    def transcript(body: TranscriptRequest):
        try:
            source = video_source(body.url)
        except ValueError as exc:
            raise HTTPException(400, 'Cole o link de um vídeo do YouTube ou de um Reel do Instagram.') from exc
        if body.mode == 'audio':
            return audio(source)
        settings = settings_store.load()
        if body.mode == 'quick':
            saved = saved_transcript(job_store, settings, source)
            if saved:
                return saved
        if source.source_type == SourceType.youtube:
            try:
                result = youtube_captions(source, settings.transcription.language)
            except Exception as exc:
                logger.info('Quick captions unavailable: %s', type(exc).__name__)
                result = None
            if result:
                return result
        raise HTTPException(404, 'Não consegui obter a transcrição pronta. Você pode transcrever o áudio ou abrir um arquivo de legenda.')

    @router.post('/transcript/file', response_model=TranscriptResult)
    async def transcript_file(request: Request, extension: str, mode: Literal['captions', 'audio'] = 'captions'):
        # Stream directly into a private temporary file. Never trust a client-supplied path.
        suffix = '.' + extension.lower()
        if mode == 'audio' and suffix in MEDIA_EXTENSIONS:
            limit = 1024 * 1024 * 1024
        elif mode == 'captions' and suffix in ('.srt', '.vtt'):
            limit = 5 * 1024 * 1024
        else:
            raise HTTPException(415, 'Formato incompatível com o modo escolhido.')
        with tempfile.TemporaryDirectory(prefix='brain-transcript-') as folder:
            path = Path(folder) / ('input' + suffix)
            size = 0
            async with await anyio.open_file(path, 'wb') as output:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, f'O arquivo excede o limite de {limit // 1048576} MB.')
                    await output.write(chunk)
            if not size:
                raise HTTPException(400, 'O arquivo está vazio.')
            if mode == 'audio':
                return await run_in_threadpool(audio, FileExtractor().extract(path))
            try:
                result = await run_in_threadpool(subtitle_text, path)
            except UnicodeDecodeError as exc:
                raise HTTPException(422, 'Use um arquivo de legenda em UTF-8.') from exc
            if not result.text:
                raise HTTPException(422, 'Não encontrei legendas com marcações de tempo nesse arquivo.')
            return result

    return router

"""Local meeting upload, processing and review endpoints."""
import json
import math
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .desktop.native_host import extension_origin
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .config import data_dir
from .models import NoteDraft
from .storage.obsidian import ObsidianVaultStorage


class Review(BaseModel):
    segments: list[dict]


def meeting_router(settings_store, secret_store=None):
    router = APIRouter(prefix='/api/meetings')
    root = data_dir() / 'meetings'
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='meeting')
    lock = threading.RLock()
    active = set()

    def remove_media(path):
        for name in ('tab.webm', 'microphone.webm'):
            (path / name).unlink(missing_ok=True)

    def cleanup_expired():
        if not root.is_dir():
            return
        now = datetime.now(timezone.utc)
        for path in root.iterdir():
            metadata = path / 'meeting.json'
            if not path.is_dir() or not metadata.is_file():
                continue
            try:
                state = json.loads(metadata.read_text(encoding='utf-8'))
                if state.get('expires_at') and datetime.fromisoformat(state['expires_at']) <= now:
                    remove_media(path)
            except (ValueError, OSError):
                continue

    cleanup_expired()

    # In-flight worker state cannot survive a desktop application restart.
    if root.is_dir():
        for directory in root.iterdir():
            metadata = directory / 'meeting.json'
            if not metadata.is_file():
                continue
            try:
                state = json.loads(metadata.read_text(encoding='utf-8'))
                if state.get('status') in ('queued', 'transcribing'):
                    state['status'] = 'failed'
                    state['error'] = 'Processamento interrompido. Tente novamente.'
                    state.setdefault('expires_at', (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat())
                    metadata.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
            except (OSError, ValueError):
                continue

    def folder(session_id):
        try:
            return root / str(uuid.UUID(session_id))
        except (ValueError, TypeError):
            raise HTTPException(400, 'Invalid meeting id')

    def load(session_id):
        path = folder(session_id) / 'meeting.json'
        if not path.is_file():
            raise HTTPException(404, 'Meeting not found')
        return json.loads(path.read_text(encoding='utf-8'))

    def save(state):
        path = folder(state['id']) / 'meeting.json'
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        tmp.replace(path)

    def process(session_id):
        from .meeting.openai_transcribe import transcribe_meeting
        try:
            with lock:
                state = load(session_id)
                state['status'] = 'transcribing'
                save(state)
            key = secret_store.get_secret('OPENAI_API_KEY') if secret_store else None
            if not key:
                raise ValueError('Configure a chave OpenAI nas configurações.')
            gemini_key = secret_store.get_secret('GEMINI_API_KEY') if secret_store else None
            if not gemini_key:
                raise ValueError('Configure a chave Gemini nas configurações.')
            segments = transcribe_meeting(folder(session_id) / 'tab.webm', folder(session_id) / 'microphone.webm',
                                           api_key=key, gemini_api_key=gemini_key,
                                           tab_offset=state.get('tab_offset', 0),
                                           microphone_offset=state.get('mic_offset', 0))
            with lock:
                state = load(session_id)
                state['segments'] = segments
                state['status'] = 'review'
                save(state)
        except Exception as exc:
            with lock:
                state = load(session_id)
                state['status'] = 'failed'
                state['error'] = str(exc)
                state.setdefault('expires_at', (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat())
                save(state)
        finally:
            with lock:
                active.discard(session_id)

    def start(session_id):
        with lock:
            state = load(session_id)
            expires = state.get('expires_at')
            if expires and datetime.fromisoformat(expires) <= datetime.now(timezone.utc):
                raise HTTPException(410, 'Meeting recovery expired')
            if session_id in active:
                return state
            state['status'] = 'queued'
            state.pop('error', None)
            save(state)
            active.add(session_id)
            executor.submit(process, session_id)
            return state

    @router.get('/preflight')
    def preflight():
        cleanup_expired()
        missing = []
        if not shutil.which('ffmpeg'):
            missing.append('FFmpeg')
        if not shutil.which('ffprobe'):
            missing.append('ffprobe')
        if not secret_store or not secret_store.get_secret('OPENAI_API_KEY'):
            missing.append('chave OpenAI')
        if not secret_store or not secret_store.get_secret('GEMINI_API_KEY'):
            missing.append('chave Gemini')
        return {'ok': not missing, 'missing': missing, 'provider': 'openai'}

    @router.post('/upload')
    async def upload(request: Request):
        origin = request.headers.get('origin', '')
        if origin and origin not in (
            extension_origin(),
            str(request.base_url).rstrip('/'),
        ):
            raise HTTPException(403, 'Invalid origin')
        form = await request.form()
        try:
            session_id = str(uuid.UUID(str(form.get('session_id', ''))))
        except ValueError as exc:
            raise HTTPException(400, 'Invalid meeting id') from exc
        target = folder(session_id)
        with lock:
            if target.exists():
                return load(session_id)
            target.mkdir(parents=True)
        try:
            try:
                tab_offset = float(form.get('tab_offset', 0))
                mic_offset = float(form.get('mic_offset', 0))
                if not all(math.isfinite(x) and 0 <= x <= 60 for x in (tab_offset, mic_offset)):
                    raise ValueError()
            except (ValueError, TypeError) as exc:
                raise HTTPException(400, 'Invalid audio offsets') from exc
            for field, filename in [('tab_audio', 'tab.webm'), ('mic_audio', 'microphone.webm')]:
                part = form.get(field)
                if not hasattr(part, 'read'):
                    raise HTTPException(400, f'Missing {field}')
                with (target / filename).open('wb') as output:
                    while chunk := await part.read(1024 * 1024):
                        output.write(chunk)
            state = {'id': session_id, 'title': str(form.get('title', 'Reunião'))[:200],
                     'status': 'queued', 'segments': [], 'tab_offset': tab_offset, 'mic_offset': mic_offset}
            save(state)
            start(session_id)
            return state
        except Exception:
            import shutil
            shutil.rmtree(target, ignore_errors=True)
            raise

    @router.get('/{session_id}')
    def get_meeting(session_id: str):
        with lock:
            state = load(session_id)
            if state.get('expires_at') and datetime.fromisoformat(state['expires_at']) <= datetime.now(timezone.utc):
                remove_media(folder(session_id))
            return state

    @router.post('/{session_id}/retry')
    def retry(session_id: str):
        with lock:
            if load(session_id)['status'] != 'failed':
                raise HTTPException(409, 'Meeting has not failed')
            return start(session_id)

    @router.post('/{session_id}/discard')
    def discard(session_id: str):
        with lock:
            state = load(session_id)
            if session_id in active:
                raise HTTPException(409, 'Wait until processing completes before discarding')
            remove_media(folder(session_id))
            state['segments'] = []
            state['status'] = 'discarded'
            save(state)
            return state

    @router.post('/{session_id}/save')
    def save_meeting(session_id: str, review: Review):
        with lock:
            state = load(session_id)
            if state['status'] == 'saved':
                return state
            if state['status'] != 'review':
                raise HTTPException(409, 'Meeting is not ready for review')
            settings = settings_store.load()
            title = state['title'] + ' ' + session_id[:8]
            lines = [f"# {title}", '', '## Transcrição', '']
            for segment in review.segments:
                start_time = max(0, int(float(segment['start'])))
                stamp = f'{start_time // 60:02d}:{start_time % 60:02d}'
                lines.append(f"**{stamp} — {segment['speaker']}**: {segment['text']}")
            storage = ObsidianVaultStorage(settings.obsidian)
            draft = NoteDraft(title=title, category=settings.obsidian.default_category)
            receipt = storage.save_note(draft, '\n\n'.join(lines), 'meeting:' + session_id)
            state.update(status='saved', saved_path=receipt.path_or_uri, deep_link=receipt.deep_link)
            save(state)
            remove_media(folder(session_id))
            return state

    return router

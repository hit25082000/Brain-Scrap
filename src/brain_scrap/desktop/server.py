import asyncio
from contextlib import asynccontextmanager
import inspect
import json
from pathlib import Path

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from uuid import UUID
from urllib.parse import quote

from ..config import AppSettings
from ..pipeline import SettingsStore
from ..models import CaptureRequest, JobNoteRequest, PageRequest
from ..secrets import SECRET_NAMES
from ..meeting_server import meeting_router
from ..meeting_jev_review import MeetingJevReviews
from .transcript_api import transcript_router, local_only
from ..storage.curated import register_test
from .capture_menu import OPTIONS
from .hotkeys import parse_hotkey


class QuickNoteInput(BaseModel):
    id: UUID
    body: str = Field(max_length=200000)
    title: str = Field(default='', max_length=512)


class SecretInput(BaseModel):
    name: str
    value: str


class PersonalTest(BaseModel):
    action: str = Field(min_length=1, max_length=1500)
    result: str = Field(min_length=1, max_length=1500)


class FileCaptureRequest(BaseModel):
    path: str
    trigger: str = 'explorer'


class VisiblePageCaptureRequest(BaseModel):
    url: str = Field(min_length=1, max_length=4096)
    title: str = Field(default='', max_length=512)
    text: str = Field(min_length=1, max_length=200000)
    note: str | None = None
    submission_id: str | None = None


async def _call(fn, *args, **kwargs):
    result = fn(*args, **kwargs)
    return await result if inspect.isawaitable(result) else result


def create_app(pipeline, settings_store, secret_store, job_store, hotkey_manager=None, capture_active_fn=None, autostart_manager=None, shutdown_fn=None, cursor_feedback_fn=None) -> FastAPI:
    from ..thought_analysis import ThoughtAnalyzer
    from ..speciality import SpecialityService
    from .speciality_api import speciality_router

    analyzer = ThoughtAnalyzer(settings_store, job_store)
    speciality = SpecialityService(settings_store, job_store) if hasattr(job_store, 'path') else None
    @asynccontextmanager
    async def lifespan(_app):
        analyzer.start()
        if speciality is not None:
            speciality.start()
        try:
            yield
        finally:
            if speciality is not None:
                speciality.stop()
            analyzer.stop()
    app = FastAPI(lifespan=lifespan)
    app.state.thought_analyzer = analyzer
    if speciality is not None:
        app.include_router(speciality_router(speciality))
    if hasattr(pipeline, '_analysis_wake'):
        pipeline._analysis_wake = analyzer.wake
        def notify_analysis(job_id):
            job = job_store.get_job(job_id)
            if job: pipeline._notify(job)
        analyzer.on_update = notify_analysis
    event_queues = set()
    app.include_router(transcript_router(pipeline, settings_store, job_store))
    app.include_router(meeting_router(settings_store, secret_store))
    meeting_jev = MeetingJevReviews(lambda: secret_store.get_secret('TYPESAFE_API_KEY'))
    app.include_router(meeting_jev.router())
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r'^(https?://(127\.0\.0\.1|localhost)(:\d+)?|(chrome-extension|moz-extension)://[a-zA-Z0-9_-]+)$',
        allow_credentials=False,
        allow_methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'],
        allow_headers=['*'],
    )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return JSONResponse(status_code=422, content={'detail': 'Invalid request'})
    static = Path(__file__).parent / 'static'
    app.mount('/static', StaticFiles(directory=static), name='static')

    def safe(value):
        value = jsonable_encoder(value)
        secrets = []
        for name in SECRET_NAMES:
            try:
                secret = secret_store.get_secret(name)
                if secret:
                    secrets.append(secret)
            except Exception:
                pass
        def clean(item):
            if isinstance(item, str):
                for secret in secrets:
                    item = item.replace(secret, '[REDACTED]')
                return item
            if isinstance(item, list):
                return [clean(v) for v in item]
            if isinstance(item, dict):
                return {clean(str(k)): clean(v) for k, v in item.items()}
            return item
        return clean(value)

    @app.get('/')
    def index():
        return FileResponse(static / 'index.html')

    @app.get('/nota-rapida', dependencies=[Depends(local_only)])
    def quick_note_page():
        return FileResponse(static / 'quick-note.html', headers={'Cache-Control': 'no-store', 'Content-Security-Policy': "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"})

    def thought_result(submission_id, row):
        vault, _, _, rel, status = row
        if status != 'completed' and not settings_store.load().thought_analysis.model:
            status = 'disabled'
        if not rel:
            return {'id': submission_id, 'analysis_status': status, 'path': None, 'uri': None}
        path = Path(vault) / rel
        uri = 'obsidian://open?vault=' + quote(Path(vault).name, safe='') + '&file=' + quote(str(Path(rel).with_suffix('')).replace('\\', '/'), safe='')
        return {'id': submission_id, 'title': path.stem, 'path': rel, 'uri': uri, 'analysis_status': status}

    @app.post('/api/quick-notes', dependencies=[Depends(local_only)])
    def create_quick_note(body: QuickNoteInput, response: Response):
        from ..storage.personal_notes import save_thought
        if not body.body.strip():
            raise HTTPException(400, 'Escreva uma nota antes de salvar.')
        submission_id = str(body.id)
        try:
            obsidian = settings_store.load().obsidian
            vault = str(Path(obsidian.vault_path).resolve(strict=True))
            try:
                row = job_store.reserve_thought(submission_id, vault, body.body, body.title)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            if row[3]:
                existing = Path(vault) / row[3]
                if not existing.is_file() or existing.resolve() != existing:
                    raise ValueError('Nota salva indisponível.')
                response.status_code = 200
                return thought_result(submission_id, row)
            path, created = save_thought(obsidian, submission_id, body.body, body.title)
            job_store.finish_thought(submission_id, path.relative_to(Path(vault)).as_posix())
            analyzer.wake()
            response.status_code = 201 if created else 200
            return thought_result(submission_id, job_store.get_thought(submission_id))
        except (ValueError, OSError) as exc:
            raise HTTPException(400, 'Não foi possível salvar no cofre configurado. Confira o caminho e as permissões.') from exc

    @app.get('/api/quick-notes/{submission_id}', dependencies=[Depends(local_only)])
    def get_quick_note(submission_id: UUID):
        row = job_store.get_thought(str(submission_id))
        if not row:
            raise HTTPException(404, 'Nota não encontrada.')
        return thought_result(str(submission_id), row)

    @app.get('/transcricao', include_in_schema=False)
    def transcript_page():
        return FileResponse(static / 'transcript.html', headers={'Referrer-Policy': 'no-referrer',
                            'Content-Security-Policy': "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"})

    @app.get('/api/health')
    async def health():
        status = await _call(hotkey_manager.get_status) if hotkey_manager else None
        return safe({'status': 'ok', 'hotkeys': status})

    @app.post('/api/shutdown')
    async def shutdown(background_tasks: BackgroundTasks, request: Request):
        origin = request.headers.get('origin')
        if origin and origin.rstrip('/') != str(request.base_url).rstrip('/'):
            raise HTTPException(403, 'Invalid origin')
        if shutdown_fn is None:
            raise HTTPException(503, 'Shutdown is unavailable')
        # A dashboard can keep the SSE response open past the desktop shutdown deadline.
        for queue in event_queues:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(None)
        background_tasks.add_task(shutdown_fn)
        return {'status': 'shutting down'}

    def job_with_analysis(job):
        result = safe(job)
        rows = job_store.analysis_for_job(job.id)
        if rows:
            result['thought_analysis'] = [{'id': sid, 'status': status, 'error': error} for sid, status, error in rows]
        return result

    @app.get('/api/jobs')
    def jobs():
        return [job_with_analysis(job) for job in job_store.list_jobs()]

    @app.post('/api/jobs/{job_id}/test', dependencies=[Depends(local_only)])
    def record_test(job_id: str, body: PersonalTest):
        try:
            return register_test(settings_store.load().obsidian, job_store, job_id, body.action, body.result)
        except (ValueError, OSError):
            raise HTTPException(400, 'Confira a nota e preencha a aplicação e o resultado.')

    @app.get('/api/jobs/{job_id}/pending-notes', dependencies=[Depends(local_only)])
    def pending_notes(job_id: str):
        if not job_store.get_job(job_id):
            raise HTTPException(404, 'Captura não encontrada.')
        return [{'submission_id': sid, 'body': body} for sid, _, body, _ in job_store.pending_scrap_notes(job_id)]

    @app.post('/api/jobs/{job_id}/note')
    async def add_job_note(job_id: str, body: JobNoteRequest):
        note = body.note.strip()
        if not note:
            raise HTTPException(400, 'Informe uma nota não vazia.')
        if not job_store.get_job(job_id):
            raise HTTPException(404, 'Job not found')
        try:
            args = (job_id, note, body.submission_id) if body.submission_id else (job_id, note)
            if inspect.iscoroutinefunction(pipeline.add_note_to_job):
                updated = await pipeline.add_note_to_job(*args)
            else:
                updated = await asyncio.to_thread(pipeline.add_note_to_job, *args)
            return safe(updated)
        except KeyError as exc:
            raise HTTPException(404, 'Job not found') from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(409 if 'Identificador já usado' in str(exc) else 400, str(exc)) from exc

    @app.get('/api/jobs/stream')
    async def stream(request: Request):
        async def events():
            loop = asyncio.get_running_loop()
            queue = asyncio.Queue(maxsize=100)
            def listener(job):
                def enqueue():
                    if queue.full():
                        queue.get_nowait()
                    queue.put_nowait(job)
                loop.call_soon_threadsafe(enqueue)
            await _call(pipeline.add_listener, listener)
            event_queues.add(queue)
            try:
                yield ': connected\n\n'
                while not await request.is_disconnected():
                    try:
                        job = await asyncio.wait_for(queue.get(), timeout=15)
                        if job is None:
                            break
                        yield 'data: ' + json.dumps(job_with_analysis(job), ensure_ascii=False) + '\n\n'
                    except asyncio.TimeoutError:
                        yield ': keepalive\n\n'
            finally:
                event_queues.discard(queue)
                await _call(pipeline.remove_listener, listener)
        return StreamingResponse(events(), media_type='text/event-stream', headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

    @app.post('/api/capture')
    async def capture(body: CaptureRequest):
        if cursor_feedback_fn:
            await _call(cursor_feedback_fn)
        if body.note is not None:
            try:
                kwargs = {'note': body.note}
                if body.submission_id is not None: kwargs['submission_id'] = body.submission_id
                return safe(await _call(pipeline.submit_url, body.url, body.trigger, **kwargs))
            except ValueError as exc:
                raise HTTPException(409 if 'Identificador já usado' in str(exc) else 400, str(exc)) from exc
        return safe(await _call(pipeline.submit_url, body.url, body.trigger))

    @app.post('/api/capture-file')
    async def capture_file(body: FileCaptureRequest):
        path = Path(body.path).expanduser()
        if not path.is_file():
            raise HTTPException(400, 'Arquivo não encontrado. Confira o caminho completo e tente de novo.')
        if cursor_feedback_fn:
            await _call(cursor_feedback_fn)
        return safe(await _call(pipeline.submit_file, str(path), body.trigger))

    @app.post('/api/capture-page', dependencies=[Depends(local_only)])
    def capture_page(body: PageRequest):
        try:
            return safe(pipeline.submit_page(body.url, body.mode))
        except ValueError as exc:
            if body.mode == 'x_archive':
                raise HTTPException(400, 'Informe o link público de um post ou foto do X.') from exc
            raise HTTPException(400, 'Informe uma página HTTP ou HTTPS pública.') from exc

    @app.get('/api/jobs/{job_id}/page/{kind}', dependencies=[Depends(local_only)])
    def page_download(job_id: str, kind: str):
        from ..storage.page_reference import page_file
        path = page_file(settings_store.load(), job_store.get_job(job_id), kind)
        if not path:
            raise HTTPException(404, 'Este arquivo não está disponível no cofre atual.')
        return FileResponse(path, filename=path.name, headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})

    @app.post('/api/capture-visible-page')
    async def capture_visible_page(body: VisiblePageCaptureRequest):
        try:
            if body.note is not None:
                kwargs = {'note': body.note}
                if body.submission_id is not None: kwargs['submission_id'] = body.submission_id
                return safe(await _call(pipeline.submit_visible_page, body.url, body.title, body.text, **kwargs))
            return safe(await _call(pipeline.submit_visible_page, body.url, body.title, body.text))
        except ValueError as exc:
            raise HTTPException(409 if 'Identificador já usado' in str(exc) else 400, str(exc)) from exc

    @app.post('/api/capture/active')
    async def capture_active():
        if capture_active_fn is None:
            raise HTTPException(503, 'Active tab capture is unavailable')
        if cursor_feedback_fn:
            await _call(cursor_feedback_fn)
        url = await _call(capture_active_fn)
        if not url:
            raise HTTPException(400, 'Could not capture an active tab URL')
        return safe(await _call(pipeline.submit_url, url, 'active-tab'))

    @app.post('/api/jobs/{job_id}/retry')
    async def retry(job_id: str):
        if not job_store.get_job(job_id):
            raise HTTPException(404, 'Job not found')
        try:
            return safe(await _call(pipeline.retry_job, job_id))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.delete('/api/jobs/{job_id}')
    def delete(job_id: str):
        if not job_store.get_job(job_id):
            raise HTTPException(404, 'Job not found')
        job_store.delete_job(job_id)
        return {'deleted': True}

    @app.get('/api/settings')
    async def get_settings():
        settings = await _call(settings_store.load)
        autostart_enabled = await _call(autostart_manager.is_enabled) if autostart_manager else None
        if autostart_enabled is not None:
            settings.desktop.start_with_windows = autostart_enabled
        return safe({'settings': settings, 'secret_status': secret_store.get_secret_status(),
            'storage_options': ['obsidian', 'json_folder', 'webhook'], 'capture_menu': OPTIONS,
            'presets': {'transcription': {'openai': ['gpt-transcribe'], 'groq': ['whisper-large-v3-turbo'], 'gemini': ['gemini-2.5-flash-lite', 'gemini-2.5-flash'], 'faster-whisper': ['small']}, 'formatter': {'openai': ['gpt-6.1-terra', 'gpt-6-luna', 'gpt-5.4-mini', 'gpt-4o-mini'], 'gemini': ['gemini-2.0-flash'], 'groq': ['llama-3.3-70b-versatile'], 'openrouter': []}},
            'hotkey_status': await _call(hotkey_manager.get_status) if hotkey_manager else None,
            'autostart_enabled': autostart_enabled})

    @app.put('/api/settings')
    async def put_settings(settings: AppSettings):
        settings.desktop.menu_hotkey = settings.desktop.menu_hotkey.strip()
        menu = None
        if settings.desktop.menu_hotkey:
            try:
                menu = parse_hotkey(settings.desktop.menu_hotkey)
            except ValueError as exc:
                raise HTTPException(400, 'Atalho do menu inválido.') from exc
            for key in settings.hotkeys:
                try:
                    if parse_hotkey(key) == menu:
                        # Existing automatic capture assignments take priority over the new default.
                        if menu == parse_hotkey('F8'):
                            settings.desktop.menu_hotkey = ''
                            menu = None
                        else:
                            raise HTTPException(400, 'Use atalhos diferentes para o menu e a captura.')
                except ValueError:
                    continue
        settings.desktop.quick_chat_hotkey = settings.desktop.quick_chat_hotkey.strip()
        quick_chat = None
        if settings.desktop.quick_chat_hotkey:
            try:
                quick_chat = parse_hotkey(settings.desktop.quick_chat_hotkey)
                if quick_chat == menu:
                    raise HTTPException(400, 'Use atalhos diferentes para o menu e o chat rápido.')
            except ValueError as exc:
                raise HTTPException(400, 'Atalho do chat rápido inválido.') from exc
            for key in settings.hotkeys:
                try:
                    if parse_hotkey(key) == quick_chat:
                        raise HTTPException(400, 'Use atalhos diferentes para captura e chat rápido.')
                except ValueError:
                    continue
        settings.desktop.transcript_hotkey = settings.desktop.transcript_hotkey.strip()
        if settings.desktop.transcript_hotkey:
            try:
                shortcut = parse_hotkey(settings.desktop.transcript_hotkey)
                if shortcut == menu:
                    raise HTTPException(400, 'Use atalhos diferentes para o menu e a transcrição.')
                if shortcut == quick_chat:
                    raise HTTPException(400, 'Use atalhos diferentes para o chat rápido e a transcrição.')
            except ValueError as exc:
                raise HTTPException(400, 'Atalho de transcrição inválido.') from exc
            for key in settings.hotkeys:
                try:
                    if parse_hotkey(key) == shortcut:
                        raise HTTPException(400, 'Use atalhos diferentes para captura e transcrição.')
                except ValueError:
                    continue
        desktop = settings.desktop
        desktop.translation_hotkey = desktop.translation_hotkey.strip()
        if desktop.translation_hotkey:
            try:
                translation = parse_hotkey(desktop.translation_hotkey)
            except ValueError as exc:
                raise HTTPException(400, 'Atalho de tradução inválido.') from exc
            for key in settings.hotkeys:
                try:
                    if parse_hotkey(key) == translation:
                        if translation == parse_hotkey('F7'):
                            desktop.translation_hotkey = ''
                            translation = None
                            break
                        raise HTTPException(400, 'Use um atalho exclusivo para a tradução.')
                except ValueError:
                    continue
            if translation is not None:
                for key in (desktop.menu_hotkey, desktop.quick_chat_hotkey, desktop.transcript_hotkey):
                    try:
                        if parse_hotkey(key) == translation:
                            raise HTTPException(400, 'Use um atalho exclusivo para a tradução.')
                    except ValueError:
                        continue
        await _call(settings_store.save, settings)
        if hotkey_manager:
            await _call(hotkey_manager.reload_hotkeys, settings.hotkeys)
        if autostart_manager:
            await _call(autostart_manager.set_enabled, settings.desktop.start_with_windows)
        return await get_settings()

    @app.put('/api/secrets')
    def put_secret(body: SecretInput):
        try:
            secret_store.set_secret(body.name, body.value)
        except ValueError:
            raise HTTPException(400, 'Invalid secret name or value')
        return {'secret_status': secret_store.get_secret_status()}

    @app.delete('/api/secrets/{name}')
    def delete_secret(name: str):
        try:
            secret_store.delete_secret(name)
        except ValueError:
            raise HTTPException(400, 'Invalid secret name')
        return {'secret_status': secret_store.get_secret_status()}

    @app.post('/api/test-connections')
    async def test_connections():
        return safe(await _call(pipeline.test_connections))

    return app

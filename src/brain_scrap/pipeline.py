from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath
import importlib.util
import logging
import shutil
import os
import threading
import time

from .config import AppSettings
from .models import CaptureJob, JobStatus, SourceType, DuplicatePolicy, ScrapedSource, PageRequest
from .scrapers import ApifyClient, ScraperRouter, URLClassifier
from .scrapers.base import canonicalize_url, instagram_post_code
from .scrapers.instagram_media import download_photos
from .scrapers.file_extractor import FileExtractor, URLShortcut
from .transcription import (TranscriptionService, OpenAITranscriptionProvider, GroqTranscriptionProvider,
                            GeminiTranscriptionProvider, FasterWhisperProvider, AudioExtractor)
from .formatter import LLMNoteFormatter, render_obsidian_markdown, format_user_note
from .formatter.llm_providers import _metadata, _source_content, DeterministicFormatter
from .storage import build_storage_registry, ObsidianVaultStorage
from .storage.curated import append_user_note
from .storage.obsidian import has_instagram_gallery


class SettingsStore:
    def __init__(self, directory=None): self.directory = directory
    def load(self): return AppSettings.load(self.directory)
    def save(self, settings): settings.save(self.directory)


class CapturePipeline:
    def __init__(self, settings_store, secret_store, job_store, scraper_router=None, transcription_service=None, formatter=None, storage_registry=None):
        self.settings_store, self.secret_store, self.job_store = settings_store, secret_store, job_store
        self.scraper_router, self.transcription_service = scraper_router, transcription_service
        self.formatter, self.storage_registry = formatter, storage_registry
        self._listeners = []
        self._analysis_wake = lambda: None
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='capture')
        self._pages = ThreadPoolExecutor(max_workers=1, thread_name_prefix='page')

    def _settings(self):
        return self.settings_store if isinstance(self.settings_store, AppSettings) else self.settings_store.load()

    def add_listener(self, cb):
        with self._lock:
            if cb not in self._listeners: self._listeners.append(cb)

    def remove_listener(self, cb):
        with self._lock:
            if cb in self._listeners: self._listeners.remove(cb)

    def _notify(self, job):
        with self._lock: listeners = list(self._listeners)
        for cb in listeners:
            try: cb(job.model_copy(deep=True))
            except Exception: pass

    def _stage(self, job, status, message=''):
        job.status, job.stage_message = status, message or status.value
        self.job_store.update_job(job)
        self._notify(job)

    def _apify(self, settings):
        token = self.secret_store.get_secret('APIFY_TOKEN') if settings.apify.enabled else None
        return ApifyClient(token, timeout_seconds=settings.apify.timeout_seconds) if token else None

    def _router(self, settings):
        if self.scraper_router is not None: return self.scraper_router
        return ScraperRouter(self._apify(settings), settings.apify, scraping=settings.scraping, transcription=settings.transcription)

    def _transcriber(self, settings):
        if self.transcription_service is not None: return self.transcription_service
        config = settings.transcription
        providers = {'openai': (OpenAITranscriptionProvider, 'OPENAI_API_KEY'), 'groq': (GroqTranscriptionProvider, 'GROQ_API_KEY'), 'gemini': (GeminiTranscriptionProvider, 'GEMINI_API_KEY')}
        if not config.provider: provider = None
        elif config.provider == 'faster-whisper': provider = FasterWhisperProvider(config.model)
        elif config.provider in providers:
            cls, name = providers[config.provider]
            key = self.secret_store.get_secret(name)
            if config.provider == 'gemini' and not key:
                openai_key = self.secret_store.get_secret('OPENAI_API_KEY')
                provider = OpenAITranscriptionProvider(openai_key) if openai_key else None
            else:
                provider = cls(key, config.model) if key else None
        else: raise ValueError('Unsupported transcription provider')
        return TranscriptionService(provider, config.mode, extractor=AudioExtractor(config.max_chunk_mb), language=config.language)

    def transcribe_audio(self, source):
        """Transcribe on explicit request, with the same provider as a full capture."""
        return self._transcriber(self._settings()).transcribe(source)

    def _formatter(self, settings):
        if self.formatter is not None: return self.formatter
        config = settings.formatter
        if not config.provider or not config.model:
            return DeterministicFormatter()
        names = {'openai': 'OPENAI_API_KEY', 'groq': 'GROQ_API_KEY', 'gemini': 'GEMINI_API_KEY', 'openrouter': 'OPENROUTER_API_KEY'}
        key = self.secret_store.get_secret(names[config.provider]) if config.provider in names else ''
        return LLMNoteFormatter(config.provider, config.model, key or '', output_language=config.output_language,
            max_input_chars=config.max_input_chars, allow_new_categories=settings.obsidian.allow_new_categories,
            default_category=settings.obsidian.default_category, decision_model=config.decision_model.strip())

    @staticmethod
    def _normalize_note(note):
        if not isinstance(note, str):
            return None
        cleaned = note.strip()
        return cleaned or None

    def _format_user_note(self, raw_note, settings):
        cleaned = self._normalize_note(raw_note)
        if not cleaned:
            return None
        formatted = format_user_note(cleaned, settings, self.secret_store)
        return formatted or None

    def _render_note(self, job, settings, source, storage):
        if job.user_note:
            job.user_note = self._format_user_note(job.user_note, settings)
        draft = self._formatter(settings).format(source, existing_categories=storage.list_existing_categories())
        draft.user_note = job.user_note
        if isinstance(storage, ObsidianVaultStorage):
            draft.raw_content = _source_content(source)
            draft.source_metadata.update(_metadata(source))
        if settings.obsidian.auto_organize_categories and not draft.category:
            draft.category = settings.obsidian.default_category
        job.category = draft.category
        job.formatted_by = draft.formatted_by or None
        job.decision_used = draft.decision_used or None
        job.excerpted = draft.excerpted
        return draft, render_obsidian_markdown(draft, settings.obsidian.include_raw_collapsible,
                                                settings.formatter.include_wikilinks)

    def _save_note(self, job, settings, source, storage, draft, markdown):
        if isinstance(storage, ObsidianVaultStorage):
            return storage.save_note(draft, markdown, source.canonical_url, curate=True, job=job, jobs=self.job_store,
                links=settings.formatter.include_wikilinks,
                partial=bool(source.metadata.get('fallback_partial') or source.metadata.get('instagram_audio_unavailable')))
        return storage.save_note(draft, markdown, source.canonical_url)

    def _run(self, job, visible_source=None):
        start = time.monotonic()
        try:
            settings = self._settings()
            self._stage(job, JobStatus.capturing)
            job.source_type = URLClassifier.classify(job.url)
            self._stage(job, JobStatus.scraping)
            source = visible_source if visible_source is not None else self._router(settings).scrape(job.url)
            job.title, job.source_type = source.title, source.source_type
            job.scraper_used = source.scraper_used or None
            if visible_source is None and source.source_type == SourceType.youtube:
                self._stage(job, JobStatus.transcribing)
                transcript_result = self._transcriber(settings).transcribe(source)
                source.raw_transcript = transcript_result.text
                job.transcription_used = source.metadata.get('caption_provider') or transcript_result.provider_used or None
            elif visible_source is None and source.source_type == SourceType.instagram and source.metadata.get('instagram_reel'):
                if settings.scraping.transcribe_instagram_reels:
                    try:
                        self._stage(job, JobStatus.transcribing)
                        transcript_result = self._transcriber(settings).transcribe(source)
                        transcript = transcript_result.text
                        if not transcript.strip():
                            raise ValueError('Empty reel transcript')
                        source.raw_transcript = transcript
                        job.transcription_used = transcript_result.provider_used or None
                    except Exception as exc:
                        logging.getLogger(__name__).warning('Instagram audio transcription unavailable: %s', type(exc).__name__)
                        source.metadata['instagram_audio_unavailable'] = True
                else:
                    source.metadata['instagram_audio_unavailable'] = True
                if not source.text.strip() and not source.raw_transcript:
                    raise ValueError('Could not retrieve the Instagram reel caption or audio')
            registry = self.storage_registry if self.storage_registry is not None else build_storage_registry(settings)
            storage = registry.get(settings.active_storage)
            post = source.source_type == SourceType.instagram and instagram_post_code(job.url)
            photos = []
            if post and source.media_urls and isinstance(storage, ObsidianVaultStorage):
                try:
                    photos = download_photos(source.media_urls)
                except Exception as exc:
                    logging.getLogger(__name__).warning('Instagram images unavailable: %s', type(exc).__name__)
                    if not source.text.strip() and not job.saved_path:
                        raise ValueError('Não foi possível baixar as imagens do Instagram.') from exc
            if post and not photos:
                source.metadata['fallback_partial'] = True
            if post and job.saved_path:
                # A previous caption-only capture already has a formatted, possibly edited note.
                if job.user_note:
                    self._stage(job, JobStatus.formatting)
                    job.user_note = self._format_user_note(job.user_note, settings)
                self._stage(job, JobStatus.saving)
                if job.user_note and isinstance(storage, ObsidianVaultStorage):
                    append_user_note(settings.obsidian, job.saved_path, job.user_note)
                action = 'updated'
            else:
                self._stage(job, JobStatus.formatting)
                draft, markdown = self._render_note(job, settings, source, storage)
                self._stage(job, JobStatus.saving)
                receipt = self._save_note(job, settings, source, storage, draft, markdown)
                job.storage_id, job.saved_path, job.deep_link = receipt.storage_id, receipt.path_or_uri, receipt.deep_link
                self.job_store.update_job(job)
                action = receipt.duplicate_action
                if action == 'skipped' and job.user_note and isinstance(storage, ObsidianVaultStorage) and job.saved_path:
                    append_user_note(settings.obsidian, job.saved_path, job.user_note)
                    action = 'note_appended'
            if photos:
                storage.attach_instagram_gallery(job.saved_path, job.url, photos)
                if action == 'skipped':
                    action = 'updated'
            job.error = None
            job.duration_ms = int((time.monotonic() - start) * 1000)
            if action != 'skipped' and source.metadata.get('instagram_audio_unavailable'):
                message = 'instagram_audio_unavailable'
            elif action != 'skipped' and source.metadata.get('fallback_partial'):
                message = 'partial_content'
            else:
                message = action
            self._stage(job, JobStatus.completed, message)
            if job.storage_id == 'obsidian':
                self.recover_pending_notes(job.id)
                job = self.job_store.get_job(job.id)
        except Exception as exc:
            job.error = str(exc)
            job.duration_ms = int((time.monotonic() - start) * 1000)
            self._stage(job, JobStatus.failed)
        return job

    def _create(self, url, trigger, trigger_key=None, page_mode=None, user_note=None):
        job = CaptureJob(url=url, trigger=trigger, trigger_key=trigger_key, page_mode=page_mode, user_note=user_note)
        self.job_store.create_job(job)
        self._notify(job)
        return job

    def _run_append_note(self, job):
        start = time.monotonic()
        try:
            settings = self._settings()
            self._stage(job, JobStatus.formatting)
            job.user_note = self._format_user_note(job.user_note, settings)
            self._stage(job, JobStatus.saving)
            if (job.user_note and job.saved_path and job.storage_id == 'obsidian'
                    and Path(job.saved_path).suffix.lower() == '.md'):
                append_user_note(settings.obsidian, job.saved_path, job.user_note)
                message = 'note_appended'
            else:
                message = 'duplicate_skipped'
            job.error = None
            job.duration_ms = int((time.monotonic() - start) * 1000)
            self._stage(job, JobStatus.completed, message)
        except Exception as exc:
            job.error = str(exc)
            job.duration_ms = int((time.monotonic() - start) * 1000)
            self._stage(job, JobStatus.failed)
        return job

    def _prepare_capture_legacy(self, value, trigger, is_file=False, trigger_key=None, note=None):
        """Deduplicate before queuing or invoking any external provider."""
        settings = self._settings()
        raw_note = self._normalize_note(note)
        with self._lock:
            if settings.obsidian.duplicate_policy == DuplicatePolicy.skip:
                active = self.job_store.find_active_duplicate(value)
                if active:
                    return active, 'skip'
                completed = self.job_store.find_completed_duplicate(value)
                if completed and completed.saved_path and Path(completed.saved_path).is_file():
                    job = self._create(str(value), trigger, trigger_key, user_note=raw_note)
                    job.title = completed.title
                    job.source_type = completed.source_type
                    job.scraper_used = completed.scraper_used
                    job.transcription_used = completed.transcription_used
                    job.decision_used = completed.decision_used
                    job.formatted_by = completed.formatted_by
                    job.excerpted = completed.excerpted
                    job.storage_id = completed.storage_id
                    job.saved_path = completed.saved_path
                    job.deep_link = completed.deep_link
                    job.category = completed.category
                    job.confidence_label, job.signal_label = completed.confidence_label, completed.signal_label
                    if (not is_file and settings.active_storage == completed.storage_id == 'obsidian'
                            and (code := instagram_post_code(value))
                            and not has_instagram_gallery(Path(completed.saved_path), code)):
                        return job, 'run'
                    if raw_note and settings.active_storage == completed.storage_id == 'obsidian':
                        self.job_store.update_job(job)
                        self._notify(job)
                        return job, 'append_note'
                    job.status = JobStatus.completed
                    job.stage_message = 'duplicate_skipped'
                    self.job_store.update_job(job)
                    self._notify(job)
                    return job, 'skip'
            return self._create(str(value), trigger, trigger_key, user_note=raw_note), 'run'

    def _prepare_capture(self, value, trigger, is_file=False, trigger_key=None, note=None, submission_id=None):
        from uuid import UUID, uuid4
        settings = self._settings()
        if is_file or settings.active_storage != 'obsidian' or not self._normalize_note(note):
            return self._prepare_capture_legacy(value, trigger, is_file, trigger_key, note)
        sid = str(UUID(submission_id)) if submission_id else str(uuid4())
        vault = str(Path(settings.obsidian.vault_path).resolve(strict=True))
        with self._lock:
            row = self.job_store.get_scrap_note(sid)
            if row:
                job = self.job_store.get_job(row[0])
                if not job or row[1] != vault or row[2] != note or canonicalize_url(job.url) != canonicalize_url(value):
                    raise ValueError('Identificador já usado para outra anotação.')
                if not row[4] and job.status == JobStatus.failed:
                    self.recover_pending_notes(job.id)
                    job = self.job_store.get_job(job.id)
                    if not self.job_store.pending_scrap_notes(job.id):
                        return job, 'skip'
                    if job.saved_path and Path(job.saved_path).is_file():
                        return job, 'drain_note'
                    job.status, job.error, job.trigger = JobStatus.queued, None, trigger
                    self.job_store.update_job(job)
                    self._notify(job)
                    return job, 'run'
                if not row[4] and job.status == JobStatus.completed and job.saved_path and Path(job.saved_path).is_file():
                    return job, 'drain_note'
                return job, 'skip'
            # Notes in Obsidian are written only by the durable service, not the formatter.
            job, mode = self._prepare_capture_legacy(value, trigger, is_file, trigger_key, None)
            self.job_store.reserve_scrap_note(sid, job.id, vault, note)
            if job.saved_path:
                self.job_store.update_job(job)
            if mode == 'skip' and job.status == JobStatus.completed:
                return job, 'drain_note'
            return job, mode

    def _find_pending_scrap(self, job, vault):
        # Only adopt a uniquely identified source note, never an outbound mention.
        import yaml
        settings = self._settings().obsidian
        root = ObsidianVaultStorage(settings)._target(vault)
        matches, identity_matches = [], []
        for path in root.rglob('*.md'):
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                continue
            try:
                content = path.read_text(encoding='utf-8-sig').replace('\r\n', '\n')
                if not content.startswith('---\n'):
                    continue
                front, sep, _ = content[4:].partition('\n---\n')
                meta = yaml.safe_load(front) if sep else None
                if not isinstance(meta, dict) or meta.get('brain_scrap') in ('thought', 'page-archive'):
                    continue
                source = meta.get('canonical_url') or meta.get('url')
                same_source = isinstance(source, str) and canonicalize_url(source) == canonicalize_url(job.url)
                if meta.get('brain_scrap_capture_id') == job.id and same_source:
                    identity_matches.append(path.resolve())
                elif settings.duplicate_policy == DuplicatePolicy.skip and same_source:
                    matches.append(path.resolve())
            except (OSError, ValueError, UnicodeError, yaml.YAMLError):
                continue
        if len(identity_matches) == 1:
            return identity_matches[0]
        if identity_matches:
            return None
        return matches[0] if len(matches) == 1 else None

    def recover_pending_notes(self, job_id=None):
        with self._lock:
            blocked_jobs = set()
            for sid, jid, body, vault in self.job_store.pending_scrap_notes(job_id):
                if jid in blocked_jobs:
                    continue
                job = self.job_store.get_job(jid)
                if not job or str(Path(self._settings().obsidian.vault_path).resolve()) != vault:
                    continue
                if not job.saved_path:
                    candidate = self._find_pending_scrap(job, Path(vault))
                    if candidate is not None:
                        from urllib.parse import quote
                        job.saved_path, job.storage_id = str(candidate), 'obsidian'
                        relative = candidate.relative_to(Path(vault)).with_suffix('').as_posix()
                        job.deep_link = 'obsidian://open?vault=' + quote(Path(vault).name, safe='') + '&file=' + quote(relative, safe='')
                        self.job_store.update_job(job)
                if not job.saved_path or job.storage_id != 'obsidian' or not Path(job.saved_path).is_file():
                    continue
                if job.status != JobStatus.completed:
                    job.status, job.error = JobStatus.completed, None
                    self.job_store.update_job(job)
                try:
                    self.add_note_to_job(jid, body, sid)
                    current = self.job_store.get_job(jid)
                    if current.stage_message == 'duplicate_skipped':
                        current.stage_message = 'note_appended'
                        self.job_store.update_job(current)
                except Exception as exc:
                    current = self.job_store.get_job(jid)
                    current.status, current.error = JobStatus.failed, str(exc)
                    self.job_store.update_job(current)
                    self._notify(current)
                    blocked_jobs.add(jid)
                    logging.getLogger(__name__).warning('Pending note could not be saved: %s', type(exc).__name__)

    def capture_url(self, url, trigger='manual', *, note=None):
        job, mode = self._prepare_capture(url, trigger, note=note)
        if mode == 'append_note':
            return self._run_append_note(job)
        if mode == 'drain_note':
            self.recover_pending_notes(job.id)
            return self.job_store.get_job(job.id)
        return self._run(job) if mode == 'run' else job

    def submit_url(self, url, trigger='manual', *, trigger_key=None, note=None, submission_id=None):
        job, mode = self._prepare_capture(url, trigger, trigger_key=trigger_key, note=note, submission_id=submission_id)
        if mode == 'append_note':
            self._executor.submit(self._run_append_note, job.model_copy(deep=True))
        elif mode == 'drain_note':
            self._executor.submit(self.recover_pending_notes, job.id)
        elif mode == 'run':
            self._executor.submit(self._run, job.model_copy(deep=True))
        return job

    def submit_page(self, url, mode='both', *, trigger_key=None):
        request = PageRequest(url=url.strip(), mode=mode)
        URLClassifier.validate(request.url)
        if mode == 'x_archive':
            from .scrapers.x_archive import post_id
            post_id(request.url)
        with self._lock:
            active = self.job_store.find_active_duplicate(request.url, page_mode=mode)
            if active:
                return active
            job = self._create(request.url, 'hotkey' if trigger_key else 'manual', trigger_key, mode)
            self._pages.submit(self._run_page, job.model_copy(deep=True))
            return job

    def _run_page(self, job):
        start = time.monotonic()
        job.source_type = SourceType.x_post if job.page_mode == 'x_archive' else SourceType.web
        job.scraper_used = {'markdown': 'Markdown', 'both': 'Design + Markdown', 'design': 'Referência de design',
                            'x_archive': 'Post do X'}.get(job.page_mode)
        try:
            from .scrapers.page_loader import load_page
            from .storage.page_reference import save_page, FOLDER
            settings = self._settings()
            self._stage(job, JobStatus.scraping)
            if job.page_mode == 'x_archive':
                import httpx
                from .scrapers.x_archive import load_archive
                from .storage.page_reference import save_x_archive
                apify = self._apify(settings)
                try:
                    with httpx.Client(timeout=15, follow_redirects=False) as client:
                        page = load_archive(job.url, settings.apify, apify, client)
                finally:
                    if apify:
                        apify.client.close()
                job.scraper_used = page.source.scraper_used + (' + Apify' if page.available and page.source.scraper_used != 'apify' else '')
                save = save_x_archive
            else:
                page = load_page(job.url, job.page_mode != 'markdown')
                save = save_page
            self._stage(job, JobStatus.saving)
            receipt = save(settings, job, page)
            job.storage_id, job.saved_path, job.deep_link = receipt.storage_id, receipt.path_or_uri, receipt.deep_link
            job.category, job.page_warnings = FOLDER, page.warnings
            job.duration_ms = int((time.monotonic() - start) * 1000)
            self._stage(job, JobStatus.completed, 'page_partial' if page.warnings else 'page_saved')
        except Exception as exc:
            logging.getLogger(__name__).warning('Page capture failed: %s', type(exc).__name__)
            job.error = str(exc) if isinstance(exc, ValueError) else 'Falha na captura. Confira o navegador e a pasta do Obsidian.'
            job.duration_ms = int((time.monotonic() - start) * 1000)
            self._stage(job, JobStatus.failed)
        return job

    def submit_visible_page(self, url, title, text, *, note=None, submission_id=None):
        kind = URLClassifier.classify(url)
        if not text.strip():
            raise ValueError('The browser tab has no visible text')
        source = ScrapedSource(url=url, canonical_url=canonicalize_url(url), source_type=kind,
                               title=title.strip() or url, text=text, scraper_used='browser-tab',
                               metadata={'fallback_partial': True})
        job, mode = self._prepare_capture(url, 'extension-page', note=note, submission_id=submission_id)
        if mode == 'append_note':
            self._executor.submit(self._run_append_note, job.model_copy(deep=True))
        elif mode == 'drain_note':
            self._executor.submit(self.recover_pending_notes, job.id)
        elif mode == 'run':
            self._executor.submit(self._run, job.model_copy(deep=True), source)
        return job

    def _run_file(self, job):
        start = time.monotonic()
        try:
            settings = self._settings()
            self._stage(job, JobStatus.capturing)
            extracted = FileExtractor().extract(job.url)
            if isinstance(extracted, URLShortcut):
                job.url = extracted.url
                self.job_store.update_job(job)
                if settings.obsidian.duplicate_policy == DuplicatePolicy.skip:
                    active = self.job_store.find_active_duplicate(job.url)
                    if active and active.id != job.id:
                        job.status = JobStatus.cancelled; job.stage_message = 'duplicate_in_progress'
                        self.job_store.update_job(job); self._notify(job)
                        return job
                    completed = self.job_store.find_completed_duplicate(job.url)
                    if completed and completed.id != job.id and completed.saved_path and Path(completed.saved_path).is_file():
                        job.status = JobStatus.completed; job.stage_message = 'duplicate_skipped'
                        job.title, job.saved_path, job.deep_link = completed.title, completed.saved_path, completed.deep_link
                        job.storage_id, job.category, job.source_type = completed.storage_id, completed.category, completed.source_type
                        job.confidence_label, job.signal_label = completed.confidence_label, completed.signal_label
                        job.transcription_used = completed.transcription_used
                        job.decision_used, job.formatted_by = completed.decision_used, completed.formatted_by
                        job.excerpted = completed.excerpted
                        self.job_store.update_job(job); self._notify(job)
                        return job
                return self._run(job)
            source = extracted
            job.title, job.source_type = source.title, source.source_type
            job.scraper_used = source.scraper_used or None
            self._stage(job, JobStatus.scraping)
            if source.metadata.get('media'):
                self._stage(job, JobStatus.transcribing)
                transcript_result = self._transcriber(settings).transcribe(source)
                source.raw_transcript = transcript_result.text
                job.transcription_used = transcript_result.provider_used or None
            self._stage(job, JobStatus.formatting)
            registry = self.storage_registry if self.storage_registry is not None else build_storage_registry(settings)
            storage = registry.get(settings.active_storage)
            draft, markdown = self._render_note(job, settings, source, storage)
            self._stage(job, JobStatus.saving)
            receipt = self._save_note(job, settings, source, storage, draft, markdown)
            job.storage_id, job.saved_path, job.deep_link = receipt.storage_id, receipt.path_or_uri, receipt.deep_link
            job.error = None
            job.duration_ms = int((time.monotonic() - start) * 1000)
            self._stage(job, JobStatus.completed, receipt.duplicate_action)
        except Exception as exc:
            job.error = str(exc)
            job.duration_ms = int((time.monotonic() - start) * 1000)
            self._stage(job, JobStatus.failed)
        return job

    def capture_file(self, file_path: str | Path, trigger: str = 'explorer') -> CaptureJob:
        job, mode = self._prepare_capture(str(file_path), trigger, is_file=True)
        return self._run_file(job) if mode == 'run' else job

    def submit_file(self, file_path: str | Path, trigger: str = 'explorer') -> CaptureJob:
        job, mode = self._prepare_capture(str(file_path), trigger, is_file=True)
        if mode == 'run': self._executor.submit(self._run_file, job.model_copy(deep=True))
        return job

    def add_note_to_job(self, job_id: str, raw_note: str, submission_id=None) -> CaptureJob:
        cleaned = self._normalize_note(raw_note)
        if not cleaned:
            raise ValueError('Informe uma nota não vazia.')
        job = self.job_store.get_job(job_id)
        if job is None:
            raise KeyError(job_id)
        if job.status != JobStatus.completed:
            raise ValueError('A captura precisa estar concluída para receber uma nota.')
        if not job.saved_path or not Path(job.saved_path).is_file():
            raise ValueError('O arquivo salvo desta captura não foi encontrado no disco.')
        if job.storage_id != 'obsidian' or Path(job.saved_path).suffix.lower() != '.md':
            raise ValueError('Notas pessoais só podem ser adicionadas a notas Markdown no Obsidian.')
        from uuid import UUID, uuid4
        from urllib.parse import quote
        from .storage import curated
        from .storage.personal_notes import save_thought, resolve_links
        from .storage.obsidian import _vault_lock, _atomic_write
        import re
        sid = str(UUID(submission_id)) if submission_id else str(uuid4())
        settings = self._settings()
        vault = Path(settings.obsidian.vault_path).resolve(strict=True)
        scrap = Path(job.saved_path).resolve(strict=True)
        root = ObsidianVaultStorage(settings.obsidian)._target(vault)
        if not scrap.is_relative_to(root):
            raise ValueError('Caminho de nota inválido.')
        with self._lock:
            formatted, done = self.job_store.reserve_scrap_note(sid, job_id, str(vault), raw_note)
            if done:
                return self.job_store.get_job(job_id)
            if formatted is None:
                candidate = self._format_user_note(cleaned, settings)
                if not candidate:
                    raise ValueError('Não foi possível formatar a anotação.')
                formatted = self.job_store.format_scrap_note(sid, candidate)
            thought, _ = save_thought(settings.obsidian, sid, raw_note)
            with _vault_lock(vault):
                before = thought.read_bytes()
                text = before.decode('utf-8')
                marker = '<!-- brain-scrap:source ' + sid + ' -->'
                rel = scrap.relative_to(vault).as_posix()
                scrap_link = ('[' + scrap.stem.replace(']', r'\]') + '](' + quote('../' + rel, safe='/') + ')') if re.search(r'[\[\]#|^]', rel) else '[[' + rel[:-3] + ']]'
                if marker not in text:
                    if thought.read_bytes() != before:
                        raise ValueError('Pensamento alterado durante a gravação.')
                    _atomic_write(thought, before + ('\n' + marker + '\n' + scrap_link + '\n').encode('utf-8'))
            thought_rel = thought.relative_to(vault).as_posix()
            import os
            relative_thought = os.path.relpath(thought, scrap.parent).replace('\\', '/')
            thought_link = ('[' + thought.stem.replace(']', r'\]') + '](' + quote(relative_thought, safe='/') + ')') if re.search(r'[\[\]#|^]', thought_rel) else '[[' + thought_rel[:-3] + ']]'
            links = resolve_links(vault, raw_note, include_existing=True)
            # Markdown targets are relative to the thought; rewrite for the scrap directory.
            adjusted = []
            for link in links:
                if '](' in link:
                    label, target = link.split('](', 1)
                    from urllib.parse import unquote
                    import os
                    dest = vault / unquote(target[:-1]).removeprefix('../')
                    link = label + '](' + quote(os.path.relpath(dest, scrap.parent).replace('\\', '/'), safe='/') + ')'
                adjusted.append(link)
            curated.append_user_note(settings.obsidian, scrap, formatted, submission_id=sid, links=[thought_link, *adjusted])
            current = self.job_store.finish_scrap_note(sid, job_id, formatted, thought.relative_to(vault).as_posix())
            self._analysis_wake()
            self._notify(current)
            return current

    def retry_job(self, job_id):
        job = self.job_store.get_job(job_id)
        if job is None: raise KeyError(job_id)
        if job.status != JobStatus.failed: raise ValueError('Only failed jobs can be retried')
        if self.job_store.pending_scrap_notes(job_id):
            self.recover_pending_notes(job_id)
            recovered = self.job_store.get_job(job_id)
            if (not self.job_store.pending_scrap_notes(job_id) or
                    (recovered.saved_path and recovered.storage_id == 'obsidian' and Path(recovered.saved_path).is_file())):
                return recovered
        if job.trigger == 'extension-page':
            raise ValueError('The browser text is no longer available; capture the open tab again')
        job.error = None
        self._stage(job, JobStatus.queued)
        if job.page_mode:
            self._pages.submit(self._run_page, job.model_copy(deep=True))
            return job
        return self._run(job)

    def test_connections(self):
        settings = self._settings()
        vault = Path(settings.obsidian.vault_path)
        vault_ok = vault.is_dir()
        target_ok = False
        if vault_ok:
            try:
                root = vault.resolve()
                name = settings.obsidian.target_folder
                win = PureWindowsPath(name)
                target = (root / name).resolve()
                if not name or win.is_absolute() or win.drive or '..' in win.parts or not target.is_relative_to(root) or target == root: raise ValueError('Invalid target folder')
                parent = target
                while not parent.exists(): parent = parent.parent
                if not parent.is_dir(): raise ValueError('Invalid target folder')
                target_ok = os.access(parent, os.W_OK)
            except (OSError, ValueError): pass
        try:
            registry = self.storage_registry if self.storage_registry is not None else build_storage_registry(settings)
            storage = registry.get(settings.active_storage).health_check()
        except Exception as exc: storage = {'ok': False, 'error': str(exc)}
        return {'obsidian_vault': {'ok': vault_ok}, 'domain_folder': {'ok': target_ok}, 'ffmpeg': {'ok': bool(shutil.which('ffmpeg'))}, 'yt_dlp': {'ok': importlib.util.find_spec('yt_dlp') is not None}, 'storage': storage, 'secrets': self.secret_store.get_secret_status()}

    def shutdown(self):
        self._executor.shutdown(wait=True)
        self._pages.shutdown(wait=True)

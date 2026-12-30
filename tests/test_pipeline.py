from contextlib import contextmanager
import httpx
import pytest
from brain_scrap import AppSettings, CapturePipeline, JobStore, SecretStore, SettingsStore
from brain_scrap.formatter import DeterministicFormatter
from brain_scrap.models import ScrapedSource, SourceType, JobStatus, TranscriptResult
from brain_scrap.storage import StorageRegistry, JsonFolderBrainStorage, WebhookBrainStorage
from brain_scrap.transcription import TranscriptionService


class Router:
    def __init__(self, source): self.source = source; self.fail = False
    def scrape(self, url):
        if self.fail: raise RuntimeError('scrape failed')
        return self.source.model_copy(deep=True)

class Audio:
    @contextmanager
    def extract(self, url): yield ['audio']

class Provider:
    def transcribe(self, audio, language): return TranscriptResult(text='Audio words', source='audio', provider_used='fake')

@pytest.fixture
def setup_pipeline(tmp_path):
    vault = tmp_path / 'vault'; vault.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault)
    secrets = SecretStore(tmp_path / 'secrets')
    store = JobStore(tmp_path / 'db')
    def make(kind, url, captions=None, registry=None):
        source = ScrapedSource(url=url, canonical_url=url, source_type=kind, title='Test note', text='Source words', raw_transcript=captions)
        router = Router(source)
        pipe = CapturePipeline(settings, secrets, store, router, TranscriptionService(Provider(), extractor=Audio()), DeterministicFormatter(), registry)
        return pipe, router
    yield settings, store, make

@pytest.mark.parametrize('kind,url,captions,expected', [
    (SourceType.x_article, 'https://x.com/i/article/123', None, 'Source words'),
    (SourceType.youtube, 'https://youtu.be/abc', 'Caption words', 'Caption words'),
    (SourceType.youtube, 'https://youtu.be/abc', None, 'Audio words'),
    (SourceType.web, 'https://example.com/', None, 'Source words'),
])
def test_capture_full_flow(setup_pipeline, kind, url, captions, expected):
    settings, store, make = setup_pipeline
    pipe, _ = make(kind, url, captions)
    seen = []; pipe.add_listener(lambda job: seen.append(job.status))
    job = pipe.capture_url(url)
    assert job.status == JobStatus.completed
    assert store.get_job(job.id).status == JobStatus.completed
    assert expected in __import__('pathlib').Path(job.saved_path).read_text(encoding='utf-8')
    assert seen[0] == JobStatus.queued and seen[-1] == JobStatus.completed
    assert (JobStatus.transcribing in seen) == (kind == SourceType.youtube)
    pipe.shutdown()

def test_duplicate_retry_and_background(setup_pipeline):
    settings, store, make = setup_pipeline
    pipe, router = make(SourceType.web, 'https://example.com/')
    first = pipe.capture_url('https://example.com/')
    second = pipe.capture_url('https://example.com/')
    assert second.saved_path == first.saved_path and second.stage_message == 'duplicate_skipped'
    router.fail = True
    failed = pipe.capture_url('https://example.com/other')
    assert failed.status == JobStatus.failed
    router.fail = False
    assert pipe.retry_job(failed.id).status == JobStatus.completed
    queued = pipe.submit_url('https://example.com/background')
    assert queued.status == JobStatus.queued
    pipe.shutdown()
    assert store.get_job(queued.id).status == JobStatus.completed


def test_partial_fallback_is_visible_in_capture_history(setup_pipeline):
    settings, store, make = setup_pipeline
    pipe, router = make(SourceType.x_post, 'https://x.com/user/status/123')
    router.source.metadata['fallback_partial'] = True
    try:
        job = pipe.capture_url('https://x.com/user/status/123')
        assert job.status == JobStatus.completed
        assert store.get_job(job.id).stage_message == 'partial_content'
    finally:
        pipe.shutdown()


def test_instagram_reel_preserves_caption_and_audio_transcript(setup_pipeline):
    from pathlib import Path
    settings, store, make = setup_pipeline
    pipe, router = make(SourceType.instagram, 'https://instagram.com/reel/ABC/')
    router.source.scraper_used = 'yt-dlp'
    router.source.metadata.update({'instagram_reel': True, 'fallback_partial': True})
    try:
        job = pipe.capture_url('https://instagram.com/reel/ABC/')
        content = Path(job.saved_path).read_text(encoding='utf-8')
        assert job.status == JobStatus.completed and job.stage_message == 'partial_content'
        assert store.get_job(job.id).scraper_used == 'yt-dlp'
        assert store.get_job(job.id).transcription_used == 'fake'
        assert 'Source words' in content and 'Audio words' in content
    finally:
        pipe.shutdown()


def test_instagram_reel_preserves_caption_when_audio_fails(setup_pipeline):
    from pathlib import Path
    settings, store, make = setup_pipeline
    pipe, router = make(SourceType.instagram, 'https://instagram.com/reel/ABC/')
    router.source.metadata.update({'instagram_reel': True, 'fallback_partial': True})
    class FailedTranscriber:
        def transcribe(self, source): raise RuntimeError('download blocked')
    pipe.transcription_service = FailedTranscriber()
    try:
        job = pipe.capture_url('https://instagram.com/reel/ABC/')
        assert job.status == JobStatus.completed and job.stage_message == 'instagram_audio_unavailable'
        assert 'Source words' in Path(job.saved_path).read_text(encoding='utf-8')
    finally:
        pipe.shutdown()


def test_instagram_reel_fails_if_no_caption_or_audio(setup_pipeline):
    settings, store, make = setup_pipeline
    pipe, router = make(SourceType.instagram, 'https://instagram.com/reel/ABC/')
    router.source.text = ''
    router.source.metadata.update({'instagram_reel': True, 'fallback_partial': True})
    class FailedTranscriber:
        def transcribe(self, source): raise RuntimeError('download blocked')
    pipe.transcription_service = FailedTranscriber()
    try:
        job = pipe.capture_url('https://instagram.com/reel/ABC/')
        assert job.status == JobStatus.failed and 'caption or audio' in job.error
    finally:
        pipe.shutdown()


def test_visible_page_is_captured_without_fetching_the_url(setup_pipeline):
    from pathlib import Path
    settings, store, make = setup_pipeline
    pipe, router = make(SourceType.web, 'https://example.com/private')
    router.fail = True
    try:
        queued = pipe.submit_visible_page('https://example.com/private', 'Open page', 'Visible article text')
        pipe.shutdown()
        job = store.get_job(queued.id)
        assert job.status == JobStatus.completed and job.stage_message == 'partial_content'
        assert 'Visible article text' in Path(job.saved_path).read_text(encoding='utf-8')
    finally:
        pipe.shutdown()

def test_switch_storage_and_connections(setup_pipeline, tmp_path, monkeypatch):
    settings, store, make = setup_pipeline
    registry = StorageRegistry(); folder = tmp_path / 'json'; folder.mkdir()
    registry.register(JsonFolderBrainStorage(folder))
    registry.register(WebhookBrainStorage('https://example.com/hook'))
    settings.active_storage = 'json_folder'
    settings.obsidian.duplicate_policy = 'rename'
    pipe, _ = make(SourceType.web, 'https://example.com/page', registry=registry)
    result = pipe.capture_url('https://example.com/page')
    assert result.status == JobStatus.completed and result.storage_id == 'json_folder'
    requests = []
    def post(url, **kwargs):
        requests.append(kwargs)
        return httpx.Response(200, request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx, 'post', post)
    settings.active_storage = 'webhook'
    result = pipe.capture_url('https://example.com/page')
    assert result.status == JobStatus.completed and requests[0]['headers']['Idempotency-Key']
    monkeypatch.setattr(pipe.secret_store, 'get_secret', lambda *a: pytest.fail('secret read during health check'))
    status = pipe.test_connections()
    assert status['obsidian_vault']['ok'] and status['domain_folder']['ok'] and status['storage']['ok']
    assert 'secrets' in status and 'yt_dlp' in status and 'ffmpeg' in status
    pipe.shutdown()

def test_settings_store(tmp_path):
    store = SettingsStore(tmp_path); settings = store.load(); settings.active_storage = 'json_folder'
    store.save(settings)
    assert store.load().active_storage == 'json_folder'


def test_connections_never_creates_vault_files(setup_pipeline, monkeypatch):
    from pathlib import Path
    import tempfile
    settings, _, make = setup_pipeline
    vault = Path(settings.obsidian.vault_path)
    (vault / 'existing.txt').write_text('keep', encoding='utf-8')
    before = sorted(str(p.relative_to(vault)) for p in vault.rglob('*'))
    monkeypatch.setattr(tempfile, 'TemporaryFile', lambda *a, **k: pytest.fail('write probe attempted'))
    pipe, _ = make(SourceType.web, 'https://example.com/')
    status = pipe.test_connections()
    assert status['obsidian_vault']['ok'] and status['domain_folder']['ok']
    assert sorted(str(p.relative_to(vault)) for p in vault.rglob('*')) == before
    pipe.shutdown()


def test_duplicate_url_skips_all_providers_and_recaptures_after_note_deletion(setup_pipeline):
    settings, store, make = setup_pipeline
    from brain_scrap.models import NoteDraft
    class CountingRouter(Router):
        calls = 0
        def scrape(self, url): self.calls += 1; return super().scrape(url)
    class CountingTranscriber:
        calls = 0
        def transcribe(self, source):
            self.calls += 1
            return TranscriptResult(text='Transcript', provider_used='test')
    class CountingFormatter:
        calls = 0
        def format(self, source, existing_categories=None):
            self.calls += 1
            return NoteDraft(title='Video note', summary='summary', source_metadata={'url': source.url, 'canonical_url': source.canonical_url})
    url = 'https://youtu.be/duplicate-id?si=one'
    source = ScrapedSource(url=url, canonical_url=url, source_type=SourceType.youtube, title='Video', text='source')
    router, transcriber, formatter = CountingRouter(source), CountingTranscriber(), CountingFormatter()
    pipe = CapturePipeline(settings, SecretStore(__import__('pathlib').Path(settings.obsidian.vault_path).parent / 'secrets'), store, router, transcriber, formatter)
    first = pipe.capture_url(url)
    duplicate = pipe.capture_url('https://youtube.com/watch?v=duplicate-id&t=20')
    assert first.status == JobStatus.completed
    assert duplicate.status == JobStatus.completed and duplicate.stage_message == 'duplicate_skipped'
    assert duplicate.saved_path == first.saved_path and duplicate.deep_link == first.deep_link and duplicate.title == first.title
    assert (router.calls, transcriber.calls, formatter.calls) == (1, 1, 1)
    __import__('pathlib').Path(first.saved_path).unlink()
    recaptured = pipe.capture_url('https://youtube.com/watch?v=duplicate-id')
    assert recaptured.status == JobStatus.completed and recaptured.stage_message != 'duplicate_skipped'
    assert (router.calls, transcriber.calls, formatter.calls) == (2, 2, 2)
    pipe.shutdown()


def test_duplicate_local_file_skips_providers_and_retries_if_note_deleted(setup_pipeline, tmp_path, monkeypatch):
    settings, store, _ = setup_pipeline
    from pathlib import Path
    file_path = tmp_path / 'audio.mp3'; file_path.write_bytes(b'test')
    source = ScrapedSource(url=file_path.as_uri(), canonical_url=file_path.as_uri(), source_type=SourceType.file, title='Audio', metadata={'media': True})
    monkeypatch.setattr('brain_scrap.pipeline.FileExtractor.extract', lambda self, path: source)
    class CountingTranscriber:
        calls = 0
        def transcribe(self, source): self.calls += 1; return TranscriptResult(text='words')
    class CountingFormatter:
        calls = 0
        def format(self, source, existing_categories=None):
            self.calls += 1
            from brain_scrap.models import NoteDraft
            return NoteDraft(title='Audio note', source_metadata={'url': source.url})
    transcriber, formatter = CountingTranscriber(), CountingFormatter()
    pipe = CapturePipeline(settings, SecretStore(tmp_path / 'secrets'), store, transcription_service=transcriber, formatter=formatter)
    first = pipe.capture_file(file_path)
    duplicate = pipe.capture_file(file_path)
    assert first.status == JobStatus.completed
    assert duplicate.stage_message == 'duplicate_skipped' and duplicate.saved_path == first.saved_path
    assert (transcriber.calls, formatter.calls) == (1, 1)
    Path(first.saved_path).unlink()
    recaptured = pipe.capture_file(file_path)
    assert recaptured.status == JobStatus.completed and recaptured.stage_message != 'duplicate_skipped'
    assert (transcriber.calls, formatter.calls) == (2, 2)
    pipe.shutdown()


def test_inflight_canonical_duplicate_returns_existing_job(setup_pipeline):
    import threading
    settings, store, make = setup_pipeline
    entered, release = threading.Event(), threading.Event()
    source = ScrapedSource(url='https://example.com/item', canonical_url='https://example.com/item', source_type=SourceType.web, title='Item')
    class BlockingRouter:
        calls = 0
        def scrape(self, url):
            self.calls += 1; entered.set(); assert release.wait(5); return source
    router = BlockingRouter()
    pipe = CapturePipeline(settings, SecretStore(__import__('pathlib').Path(settings.obsidian.vault_path).parent / 'secrets'), store, router, formatter=DeterministicFormatter())
    first = pipe.submit_url('https://example.com/item?utm_source=first')
    assert entered.wait(5)
    second = pipe.submit_url('https://www.example.com/item?fbclid=second')
    assert second.id == first.id and router.calls == 1
    release.set(); pipe.shutdown()
    assert store.get_job(first.id).status == JobStatus.completed
    assert store.find_active_duplicate('https://example.com/item') is None


def test_async_duplicate_annotations_durable_api(tmp_path, monkeypatch):
    import threading
    from uuid import uuid4
    from pathlib import Path
    from fastapi.testclient import TestClient
    from brain_scrap.desktop.server import create_app
    from brain_scrap.config import AppSettings
    vault = tmp_path / 'vault'; vault.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); secrets = SecretStore(tmp_path)
    started, release = threading.Event(), threading.Event()
    url = 'https://example.com/teste'
    source = ScrapedSource(url=url, canonical_url=url, source_type=SourceType.web, title='Fonte', text='Fonte original')
    class WaitingRouter:
        def scrape(self, _):
            started.set(); assert release.wait(10); return source
    pipe = CapturePipeline(SettingsStore(tmp_path), secrets, jobs, scraper_router=WaitingRouter(), formatter=DeterministicFormatter())
    monkeypatch.setattr(pipe, '_format_user_note', lambda note, _: note)
    client = TestClient(create_app(pipe, SettingsStore(tmp_path), secrets, jobs))
    a, b = str(uuid4()), str(uuid4())
    first = client.post('/api/capture', json={'url':url, 'note':'Primeira anotação', 'submission_id':a})
    assert first.status_code == 200 and started.wait(5)
    second = client.post('/api/capture-visible-page', json={'url':url, 'title':'Fonte', 'text':'Visível', 'note':'Segunda anotação', 'submission_id':b})
    assert second.status_code == 200 and first.json()['id'] == second.json()['id']
    assert len(jobs.pending_scrap_notes(first.json()['id'])) == 2
    assert client.post('/api/capture', json={'url':url, 'note':'Primeira anotação', 'submission_id':a}).json()['id'] == first.json()['id']
    assert client.post('/api/capture', json={'url':url, 'note':'Mudou', 'submission_id':a}).status_code == 409
    release.set(); pipe.shutdown()
    job = jobs.get_job(first.json()['id'])
    text = Path(job.saved_path).read_text(encoding='utf-8')
    assert text.splitlines().count('Primeira anotação') == text.splitlines().count('Segunda anotação') == 1
    assert len(list((vault / 'thoughts').glob('*.md'))) == 2
    assert client.post('/api/capture', json={'url':url, 'note':'Primeira anotação', 'submission_id':a}).json()['id'] == job.id
    assert len(list((vault / 'thoughts').glob('*.md'))) == 2


def test_visible_capture_retry_after_restart_needs_no_browser(tmp_path, monkeypatch):
    from uuid import uuid4
    from pathlib import Path
    from fastapi.testclient import TestClient
    from brain_scrap.desktop.server import create_app
    from brain_scrap.storage import curated
    vault = tmp_path / 'vault'; vault.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); secrets = SecretStore(tmp_path)
    pipe = CapturePipeline(SettingsStore(tmp_path), secrets, jobs, formatter=DeterministicFormatter())
    monkeypatch.setattr(pipe, '_format_user_note', lambda note, _: note)
    client = TestClient(create_app(pipe, SettingsStore(tmp_path), secrets, jobs))
    original = curated.append_user_note
    monkeypatch.setattr(curated, 'append_user_note', lambda *a, **k: (_ for _ in ()).throw(OSError('falha simulada')))
    response = client.post('/api/capture-visible-page', json={'url':'https://example.com/visible', 'title':'Fonte', 'text':'Texto da aba', 'note':'Nota recuperável', 'submission_id':str(uuid4())})
    assert response.status_code == 200
    jid = response.json()['id']; pipe.shutdown()
    failed = jobs.get_job(jid)
    assert failed.status == JobStatus.failed and Path(failed.saved_path).is_file()
    assert jobs.pending_scrap_notes(jid)
    monkeypatch.setattr(curated, 'append_user_note', original)
    restarted_jobs = JobStore(tmp_path)
    restarted = CapturePipeline(SettingsStore(tmp_path), secrets, restarted_jobs, formatter=DeterministicFormatter())
    monkeypatch.setattr(restarted, '_format_user_note', lambda note, _: note)
    client2 = TestClient(create_app(restarted, SettingsStore(tmp_path), secrets, restarted_jobs))
    retried = client2.post(f'/api/jobs/{jid}/retry')
    assert retried.status_code == 200 and retried.json()['status'] == 'completed'
    text = Path(failed.saved_path).read_text(encoding='utf-8')
    assert text.splitlines().count('Nota recuperável') == 1
    assert not restarted_jobs.pending_scrap_notes(jid)
    restarted.shutdown()


def test_recover_saved_file_when_receipt_was_lost(tmp_path, monkeypatch):
    from uuid import uuid4
    from pathlib import Path
    from fastapi.testclient import TestClient
    from brain_scrap.desktop.server import create_app
    vault = tmp_path / 'vault'; vault.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); secrets = SecretStore(tmp_path)
    pipe = CapturePipeline(SettingsStore(tmp_path), secrets, jobs, formatter=DeterministicFormatter())
    monkeypatch.setattr(pipe, '_format_user_note', lambda note, _: note)
    save = pipe._save_note
    def interrupted(*args):
        save(*args)
        raise OSError('interrupção depois do Markdown')
    monkeypatch.setattr(pipe, '_save_note', interrupted)
    client = TestClient(create_app(pipe, SettingsStore(tmp_path), secrets, jobs))
    result = client.post('/api/capture-visible-page', json={'url':'https://example.com/lost', 'title':'Fonte', 'text':'Original', 'note':'Nota salva', 'submission_id':str(uuid4())})
    jid = result.json()['id']; pipe.shutdown()
    assert jobs.get_job(jid).saved_path is None
    restarted_jobs = JobStore(tmp_path)
    restarted = CapturePipeline(SettingsStore(tmp_path), secrets, restarted_jobs, formatter=DeterministicFormatter())
    monkeypatch.setattr(restarted, '_format_user_note', lambda note, _: note)
    client2 = TestClient(create_app(restarted, SettingsStore(tmp_path), secrets, restarted_jobs))
    assert client2.post(f'/api/jobs/{jid}/retry').status_code == 200
    job = restarted_jobs.get_job(jid)
    assert job.status == JobStatus.completed and Path(job.saved_path).is_file()
    assert Path(job.saved_path).read_text(encoding='utf-8').splitlines().count('Nota salva') == 1
    assert not restarted_jobs.pending_scrap_notes(jid)
    restarted.shutdown()


def test_resubmit_failed_visible_capture_with_same_identity(tmp_path, monkeypatch):
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from brain_scrap.desktop.server import create_app
    vault = tmp_path / 'vault'; vault.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); secrets = SecretStore(tmp_path)
    pipe = CapturePipeline(SettingsStore(tmp_path), secrets, jobs, formatter=DeterministicFormatter())
    def fail(*_): raise OSError('falha simulada')
    monkeypatch.setattr(pipe, '_save_note', fail)
    client = TestClient(create_app(pipe, SettingsStore(tmp_path), secrets, jobs), base_url='http://localhost')
    sid = str(uuid4()); url = 'https://example.com/perdida'
    first = client.post('/api/capture-visible-page', json={'url':url, 'title':'Teste', 'text':'Aba anterior', 'note':'Texto preservado', 'submission_id':sid})
    jid = first.json()['id']; pipe.shutdown()
    assert jobs.get_job(jid).status == JobStatus.failed
    restarted_jobs = JobStore(tmp_path)
    class Router:
        def scrape(self, _): return ScrapedSource(url=url, canonical_url=url, source_type=SourceType.web, title='Fonte', text='Nova captura')
    newpipe = CapturePipeline(SettingsStore(tmp_path), secrets, restarted_jobs, scraper_router=Router(), formatter=DeterministicFormatter())
    monkeypatch.setattr(newpipe, '_format_user_note', lambda n, _: n)
    client2 = TestClient(create_app(newpipe, SettingsStore(tmp_path), secrets, restarted_jobs), base_url='http://localhost')
    pending = client2.get(f'/api/jobs/{jid}/pending-notes')
    assert pending.status_code == 200 and pending.json()[0]['body'] == 'Texto preservado' and pending.json()[0]['submission_id'] == sid
    again = client2.post('/api/capture', json={'url':url, 'note':'Texto preservado', 'submission_id':sid})
    assert again.status_code == 200 and again.json()['id'] == jid
    newpipe.shutdown()
    assert restarted_jobs.get_job(jid).status == JobStatus.completed
    assert not restarted_jobs.pending_scrap_notes(jid)


def test_queued_capture_pending_is_recoverable_after_restart(tmp_path):
    from uuid import uuid4
    vault = tmp_path / 'vault'; vault.mkdir()
    jobs = JobStore(tmp_path)
    job = jobs.create_job(__import__('brain_scrap.models', fromlist=['CaptureJob']).CaptureJob(url='https://example.org/queued', trigger='extension-page'))
    sid = str(uuid4()); jobs.reserve_scrap_note(sid, job.id, str(vault.resolve()), 'Texto na fila')
    restarted = JobStore(tmp_path)
    assert restarted.recover_interrupted_jobs() == 1
    assert restarted.get_job(job.id).status == JobStatus.failed
    assert restarted.pending_scrap_notes(job.id)[0][0:3] == (sid, job.id, 'Texto na fila')

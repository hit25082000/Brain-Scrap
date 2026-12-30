import html
from pathlib import Path
import shutil
import subprocess

from fastapi.testclient import TestClient
import pytest

from brain_scrap import AppSettings, CapturePipeline, JobStore, SecretStore, SettingsStore
from brain_scrap.__main__ import _transcript_page
from brain_scrap.desktop import transcript_api
from brain_scrap.desktop.hotkeys import HotkeyManager
from brain_scrap.desktop.server import create_app
from brain_scrap.models import CaptureJob, TranscriptResult
from brain_scrap.transcription import TranscriptionService


YOUTUBE = 'https://www.youtube.com/watch?v=video_1'
REEL = 'https://www.instagram.com/reel/abc-123/'


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_DIR', str(tmp_path))
    settings = AppSettings()
    vault = tmp_path / 'vault'
    vault.mkdir()
    settings.obsidian.vault_path = str(vault)
    settings.transcription.mode = 'always_transcribe'
    settings.apify.use_for_youtube = True
    store, secrets, jobs = SettingsStore(tmp_path), SecretStore(tmp_path), JobStore(tmp_path)
    store.save(settings)
    pipeline = CapturePipeline(store, secrets, jobs)
    monkeypatch.setattr(pipeline, '_formatter', lambda *_: pytest.fail('Unexpected note formatter'))
    monkeypatch.setattr(pipeline, 'transcribe_audio', lambda *_: pytest.fail('Unexpected audio request'))
    monkeypatch.setattr(transcript_api, 'youtube_captions', lambda *_: pytest.fail('Unexpected public request'))
    try:
        with TestClient(create_app(pipeline, store, secrets, jobs), base_url='http://127.0.0.1:18765') as client:
            yield client, pipeline, jobs, vault
    finally:
        pipeline.shutdown()


def test_page_and_default_captions_skip_ai_and_note(desk, monkeypatch):
    client, _, jobs, vault = desk
    assert client.get('/transcricao').status_code == 200
    for asset in ['transcript.css', 'transcript.js']:
        assert client.get('/static/' + asset).status_code == 200
    def captions(source, language):
        assert source.url == YOUTUBE and language == 'auto'
        return TranscriptResult(text='Fala', source='captions', provider_used='yt-dlp')
    monkeypatch.setattr(transcript_api, 'youtube_captions', captions)
    response = client.post('/api/transcript', json={'url': 'https://youtu.be/video_1?si=private'})
    assert response.json()['text'] == 'Fala'
    assert response.headers['cache-control'] == 'no-store'
    assert not jobs.list_jobs() and not list(vault.iterdir())


@pytest.mark.parametrize('url', ['file:///C:/password', 'http://127.0.0.1/video', 'https://example.org/',
    'https://youtube.com.attacker.invalid/watch?v=abc', 'https://youtube.com/shorts/invalid/path',
    'https://youtube.com/watch?v=%2Finvalid', 'https://instagram.com/p/photo/', 'https://user:pw@youtu.be/abc'])
def test_rejects_other_sources(desk, url):
    client = desk[0]
    response = client.post('/api/transcript', json={'url': url, 'mode': 'audio'})
    assert response.status_code == 400 and url not in response.text


@pytest.mark.parametrize('header', [{'origin':'https://other.test'}, {'origin':'null'}, {'host':'other.test'}])
def test_only_local_page_can_trigger_transcription(desk, header):
    client = desk[0]
    assert client.post('/api/transcript', json={'url': YOUTUBE, 'mode':'audio'}, headers=header).status_code == 403
    assert client.post('/api/transcript/file?extension=mp4&mode=audio', content=b'bad', headers=header).status_code == 403


def test_reel_does_not_substitute_description_for_speech(desk, monkeypatch):
    client, pipeline, jobs, _ = desk
    assert client.post('/api/transcript', json={'url': REEL}).status_code == 404
    def audio(source):
        assert source.url == REEL
        return TranscriptResult(text='Transcrição real', provider_used='test')
    monkeypatch.setattr(pipeline, 'transcribe_audio', audio)
    r = client.post('/api/transcript', json={'url': REEL + '?igsh=private', 'mode':'audio'})
    assert r.json()['text'] == 'Transcrição real'
    assert not jobs.list_jobs()


def test_explicit_audio_bypasses_captions_with_sanitized_url(desk, monkeypatch):
    client, pipeline, jobs, _ = desk
    monkeypatch.setattr(transcript_api, 'youtube_captions', lambda *_: None)
    assert client.post('/api/transcript', json={'url':YOUTUBE}).status_code == 404
    def transcribe(source):
        assert source.url == YOUTUBE
        return TranscriptResult(text='Áudio', provider_used='gemini')
    monkeypatch.setattr(pipeline, 'transcribe_audio', transcribe)
    result = client.post('/api/transcript', json={'url':'https://youtube.com/shorts/video_1?si=private', 'mode':'audio'})
    assert result.json()['source'] == 'audio' and result.json()['text'] == 'Áudio'
    assert not jobs.list_jobs()


@pytest.mark.parametrize('heading', ['Conteúdo original / transcrição', 'Raw content / transcript'])
def test_saved_note_is_reused_without_network_and_only_when_matched(desk, monkeypatch, heading):
    client, _, jobs, vault = desk
    note = vault / 'note.md'
    expected = 'Antes & depois <texto>'
    content = (f'---\ncanonical_url: {YOUTUBE}\nsource_type: youtube\n---\n# Summary\n'
               f'<details>\n<summary>{heading}</summary>\n\n<pre>{html.escape(expected)}</pre>\n</details>\n')
    note.write_text(content, encoding='utf-8')
    job = jobs.create_job(CaptureJob(url='https://youtube.com/shorts/video_1', status='completed', storage_id='obsidian',
        source_type='youtube', saved_path=str(note), transcription_used='gemini'))
    response = client.post('/api/transcript', json={'url':'https://youtu.be/video_1?t=1'})
    assert response.json()['text'] == expected and response.json()['source'] == 'obsidian'
    monkeypatch.setattr(transcript_api, 'youtube_captions', lambda *_: None)
    assert client.post('/api/transcript', json={'url':YOUTUBE, 'mode':'captions'}).status_code == 404
    note.write_text(content.replace('video_1', 'other'), encoding='utf-8')
    assert client.post('/api/transcript', json={'url':YOUTUBE}).status_code == 404
    outside = vault.parent / 'outside.md'
    outside.write_text(content, encoding='utf-8')
    job.saved_path = str(outside)
    jobs.update_job(job)
    assert client.post('/api/transcript', json={'url':YOUTUBE}).status_code == 404
    assert len(jobs.list_jobs()) == 1


@pytest.mark.parametrize('ext, content', [
    ('SRT', '1\r\n00:00:01,000 --> 00:00:02,200\r\n<i>Olá</i> &amp; oi\r\n\r\n2\r\n00:00:03,000 --> 00:00:04,000\r\n123'),
    ('vtt', 'WEBVTT\n\nfrase\n00:01.000 --> 00:02.000 align:start\nOlá &amp; oi\n\n00:03.000 --> 00:04.000\n123')
])
def test_subtitle_upload_only_returns_spoken_text(desk, ext, content):
    client, _, jobs, _ = desk
    result = client.post('/api/transcript/file?extension=' + ext, content=content.encode('utf-8-sig'))
    assert result.status_code == 200 and result.json()['text'] == 'Olá & oi\n123'
    assert result.json()['source'] == 'subtitle_file' and not jobs.list_jobs()


def test_file_mode_size_and_errors(desk, monkeypatch):
    client, pipeline, _, _ = desk
    send = lambda suffix, body: client.post('/api/transcript/file?extension=' + suffix, content=body)
    assert send('mp4', b'no audio by default').status_code == 415
    assert send('../file&mode=audio', b'not a path').status_code == 415
    assert send('srt', b'no timestamps').status_code == 422
    assert send('vtt', b'').status_code == 400
    assert send('vtt', b'x' * (5 * 1024 * 1024 + 1)).status_code == 413
    files = []
    def transcribe(source):
        path = Path(source.metadata['file_path'])
        assert path.read_bytes() == b'media'
        files.append(path)
        raise RuntimeError('do-not-echo')
    monkeypatch.setattr(pipeline, 'transcribe_audio', transcribe)
    response = send('mp4&mode=audio', b'media')
    assert response.status_code == 502 and 'do-not-echo' not in response.text
    assert len(files) == 1 and not files[0].exists()


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='needs FFmpeg')
def test_mp4_through_real_audio_extractor(desk, tmp_path, monkeypatch):
    client, pipeline, jobs, _ = desk
    sample = tmp_path / 'sample.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=128x96:d=1',
                    '-f', 'lavfi', '-i', 'sine=duration=1', '-c:v', 'mpeg4', '-c:a', 'aac', str(sample)], check=True)
    class Provider:
        def transcribe(self, audio, language):
            assert audio.suffix == '.mp3' and audio.stat().st_size > 2000
            return TranscriptResult(text='Teste', provider_used='mock')
    pipeline.transcription_service = TranscriptionService(Provider())
    monkeypatch.setattr(pipeline, 'transcribe_audio', CapturePipeline.transcribe_audio.__get__(pipeline))
    r = client.post('/api/transcript/file?extension=mp4&mode=audio', content=sample.read_bytes())
    assert r.status_code == 200 and r.json()['text'] == 'Teste'
    assert not jobs.list_jobs()


def test_shortcut_handles_duplicates_and_only_forwards_video_ids(desk):
    client = desk[0]
    base = 'http://127.0.0.1:18765'
    assert _transcript_page(base, 'https://example.org/private') == base + '/transcricao'
    assert _transcript_page(base, 'https://youtu.be/video_1?si=private').endswith('#url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3Dvideo_1')
    settings = client.get('/api/settings').json()['settings']
    assert settings['desktop']['transcript_hotkey'] == ''
    assert settings['desktop']['quick_chat_hotkey'] == 'F10'
    settings['desktop']['transcript_hotkey'] = 'F10'
    assert client.put('/api/settings', json=settings).status_code == 400
    settings['desktop']['transcript_hotkey'] = 'Alt+Ctrl+S'
    assert client.put('/api/settings', json=settings).status_code == 400
    settings['desktop']['transcript_hotkey'] = 'F11'
    assert client.put('/api/settings', json=settings).status_code == 200
    settings['desktop']['transcript_hotkey'] = ''
    assert client.put('/api/settings', json=settings).status_code == 200
    capture, quick = lambda key: None, lambda key: None
    manager = HotkeyManager(['F9'], capture, extra_bindings=lambda: {'F9': quick, 'F10': quick})
    assert manager._bindings() == [('F9', capture), ('F10', quick)]


def test_hotkey_detail_survives_history_and_duplicate_skip(desk):
    client, pipeline, jobs, vault = desk
    note = vault / 'saved.md'
    note.write_text('Original', encoding='utf-8')
    jobs.create_job(CaptureJob(url=YOUTUBE, status='completed', storage_id='obsidian',
                               source_type='youtube', saved_path=str(note)))
    job = pipeline.submit_url(YOUTUBE, 'hotkey', trigger_key='F9')
    assert job.stage_message == 'duplicate_skipped'
    assert client.get('/api/jobs').json()[0]['trigger_key'] == 'F9'
    assert note.read_text(encoding='utf-8') == 'Original'

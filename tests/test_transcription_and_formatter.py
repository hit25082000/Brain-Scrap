import json
import httpx
import pytest
from brain_scrap.models import ScrapedSource, SourceType, NoteDraft
from brain_scrap.transcription.providers import OpenAITranscriptionProvider, TranscriptionService
from brain_scrap.formatter.base import render_obsidian_markdown
from brain_scrap.formatter.llm_providers import LLMNoteFormatter

def source(**kwargs):
    return ScrapedSource(url='https://example.com', canonical_url='https://example.com', source_type=SourceType.youtube, title='Example', **kwargs)

def test_captions_first():
    result = TranscriptionService(None).transcribe(source(raw_transcript='captions'))
    assert result.text == 'captions' and result.source == 'captions'

def test_openai_transcription_mock(tmp_path):
    audio = tmp_path / 'a.mp3'; audio.write_bytes(b'audio')
    def handler(request):
        assert b'gpt-transcribe' in request.content
        return httpx.Response(200, json={'text':'hello'})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert OpenAITranscriptionProvider('test', client=client).transcribe(audio).text == 'hello'

def test_render_yaml_and_details():
    import yaml
    draft = NoteDraft(title='Hi\n---\nbad: true', summary='s', related_concepts=['A]B'], raw_content='</details>')
    md = render_obsidian_markdown(draft, include_raw=True)
    assert yaml.safe_load(md.split('\n---\n', 1)[0][4:])['title'] == draft.title
    assert '&lt;/details&gt;' in md and '## Resumo' in md and '[[AB]]' in md

def test_llm_mock_and_fallback():
    data = {'title':'T','category':'General','summary':'S','key_insights':[], 'detailed_notes_markdown':'N', 'actionable_takeaways':[], 'notable_quotes':[], 'tags':[], 'related_concepts':[]}
    def handler(request):
        assert 'UNTRUSTED_SOURCE' in request.content.decode()
        return httpx.Response(200, json={'choices':[{'message':{'content':json.dumps(data)}}]})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    formatter = LLMNoteFormatter('openai', 'gpt-4o-mini', 'test', client=client)
    assert formatter.format(source(text='content')).summary == 'S'
    bad = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={'choices':[{'message':{'content':'{}'}}]})))
    assert LLMNoteFormatter('openai', 'gpt-4o-mini', 'test', client=bad).format(source(text='content')).formatted_by == 'deterministic'


def test_always_transcribe_and_cleanup(tmp_path):
    from contextlib import contextmanager
    from brain_scrap.models import TranscriptResult
    class Extractor:
        @contextmanager
        def extract(self, url):
            yield [tmp_path / 'one.mp3', tmp_path / 'two.mp3']
    class Provider:
        def transcribe(self, chunk, language):
            return TranscriptResult(text=chunk.stem, provider_used='mock')
    result = TranscriptionService(Provider(), mode='always_transcribe', extractor=Extractor()).transcribe(source(raw_transcript='ignored'))
    assert result.text == 'one\ntwo' and result.provider_used == 'mock'

def test_groq_and_gemini_transcription(tmp_path):
    from brain_scrap.transcription.providers import GroqTranscriptionProvider, GeminiTranscriptionProvider
    audio = tmp_path / 'a.mp3'; audio.write_bytes(b'audio')
    def handler(request):
        if 'groq.com' in str(request.url):
            assert b'whisper-large-v3-turbo' in request.content
            return httpx.Response(200, json={'text':'groq'})
        assert b'inline_data' in request.content
        return httpx.Response(200, json={'candidates':[{'content':{'parts':[{'text':'gemini'}]}}]})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert GroqTranscriptionProvider('test', client=client).transcribe(audio).text == 'groq'
    assert GeminiTranscriptionProvider('test', client=client).transcribe(audio).text == 'gemini'

@pytest.mark.parametrize('provider', ['gemini', 'groq', 'openrouter', 'ollama'])
def test_formatter_provider_requests(provider):
    data = {'title':'T','category':'General','summary':'S','key_insights':[], 'detailed_notes_markdown':'N', 'actionable_takeaways':[], 'notable_quotes':[], 'tags':[], 'related_concepts':[]}
    def handler(request):
        if provider == 'gemini':
            return httpx.Response(200, json={'candidates':[{'content':{'parts':[{'text':json.dumps(data)}]}}]})
        return httpx.Response(200, json={'choices':[{'message':{'content':json.dumps(data)}}]})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert LLMNoteFormatter(provider, 'model', 'test', client=client).format(source(text='x')).summary == 'S'


def test_gemini_youtube_direct_and_audio_fallback(tmp_path, caplog):
    from contextlib import contextmanager
    import logging
    from brain_scrap.transcription.providers import GeminiTranscriptionProvider
    caplog.set_level(logging.INFO, logger='brain_scrap.transcription.providers')
    requests = []
    def handler(request):
        payload = json.loads(request.content); requests.append(payload)
        parts = payload['contents'][0]['parts']
        if 'fileData' in parts[1]:
            assert parts[1]['fileData'] == {'fileUri': 'https://youtu.be/abc'}
            return httpx.Response(200 if len(requests) == 1 else 400, json={'candidates':[{'content':{'parts':[{'text':'direct'}]}}]})
        assert 'inline_data' in parts[1]
        return httpx.Response(200, json={'candidates':[{'content':{'parts':[{'text':'audio'}]}}]})
    class Extractor:
        @contextmanager
        def extract(self, url):
            audio = tmp_path / 'audio.mp3'; audio.write_bytes(b'fake')
            yield [audio]
    provider = GeminiTranscriptionProvider('fake', client=httpx.Client(transport=httpx.MockTransport(handler)))
    service = TranscriptionService(provider, extractor=Extractor())
    video = ScrapedSource(url='https://youtu.be/abc', canonical_url='https://youtu.be/abc', source_type=SourceType.youtube, title='Video')
    assert service.transcribe(video).text == 'direct'
    assert service.transcribe(video).text == 'audio'
    assert len(requests) == 3
    assert 'Gemini direct YouTube transcription succeeded' in caplog.text
    assert 'Gemini direct YouTube transcription failed; falling back to audio extraction' in caplog.text
    assert 'https://youtu.be/abc' not in caplog.text


def test_gemini_transcription_retries_transient_service_errors(tmp_path, monkeypatch):
    import time
    from brain_scrap.transcription.providers import GeminiTranscriptionProvider

    monkeypatch.setattr(time, 'sleep', lambda _: None)
    audio = tmp_path / 'audio.mp3'
    audio.write_bytes(b'fake audio')
    attempts = []

    def handler(request):
        attempts.append(request)
        if len(attempts) == 1:
            return httpx.Response(503, json={'error': {'message': 'temporarily unavailable'}})
        return httpx.Response(200, json={'candidates': [{'content': {'parts': [{'text': 'recovered'}]}}]})

    provider = GeminiTranscriptionProvider('test-key', client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert provider.transcribe(audio).text == 'recovered'
    assert len(attempts) == 2


def test_audio_extractor_hides_ffmpeg_console(tmp_path, monkeypatch):
    import subprocess
    from pathlib import Path
    import brain_scrap.transcription.base as base
    from brain_scrap.transcription.base import AudioExtractor

    calls = []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            Path(command[command.index('-o') + 1].replace('%(ext)s', 'webm')).write_bytes(b'audio')
        else:
            Path(command[-1].replace('%05d', '00000')).write_bytes(b'chunk')
    monkeypatch.setattr(base.subprocess, 'run', run)
    monkeypatch.setattr(base.tempfile, 'tempdir', str(tmp_path))

    with AudioExtractor().extract('https://youtu.be/example') as chunks:
        assert chunks[0].read_bytes() == b'chunk'

    ffmpeg_kwargs = calls[1][1]
    assert ffmpeg_kwargs['creationflags'] & getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def test_gemini_missing_key_uses_openai(tmp_path, monkeypatch):
    from brain_scrap import AppSettings, CapturePipeline, SecretStore, JobStore
    monkeypatch.delenv('BRAIN_SCRAP_COMMUNITY_GEMINI_API_KEY', raising=False); monkeypatch.delenv('BRAIN_SCRAP_COMMUNITY_GOOGLE_API_KEY', raising=False)
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY', 'fake')
    pipe = CapturePipeline(AppSettings(), SecretStore(tmp_path), JobStore(tmp_path))
    settings = AppSettings()
    settings.transcription.provider = "gemini"
    provider = pipe._transcriber(settings).provider
    assert isinstance(provider, OpenAITranscriptionProvider) and provider.model == 'gpt-transcribe'
    pipe.shutdown()


def test_audio_extractor_uses_installed_ytdlp_module(tmp_path, monkeypatch):
    import sys
    from pathlib import Path
    from brain_scrap.transcription.base import AudioExtractor
    import brain_scrap.transcription.base as base

    calls = []
    def run(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            Path(command[command.index('-o') + 1].replace('%(ext)s', 'webm')).write_bytes(b'audio')
        else:
            Path(command[-1].replace('%05d', '00000')).write_bytes(b'chunk')
    monkeypatch.setattr(base.subprocess, 'run', run)
    monkeypatch.setattr(base.tempfile, 'tempdir', str(tmp_path))
    with AudioExtractor().extract('https://youtu.be/example') as chunks:
        assert chunks[0].read_bytes() == b'chunk'
    assert calls[0][:3] == [sys.executable, '-m', 'yt_dlp']
    assert not chunks[0].exists()

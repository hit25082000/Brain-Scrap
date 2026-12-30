import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from brain_scrap import AppSettings, CapturePipeline, JobStore, SecretStore, SettingsStore
from brain_scrap.desktop.server import create_app
from brain_scrap.formatter.base import render_obsidian_markdown
from brain_scrap.formatter.llm_providers import LLMNoteFormatter, DeterministicFormatter
from brain_scrap.models import CaptureJob, ScrapedSource
from brain_scrap.transcription import OpenAITranscriptionProvider
from brain_scrap.transcription.quick import job_transcript

URL = 'https://www.youtube.com/watch?v=demosource1'
ORIGIN = 'http://127.0.0.1:18765'
EXTENSION = 'chrome-extension://' + 'a' * 32


def video(text):
    return ScrapedSource(source_type='youtube', title='Aula', url=URL, canonical_url=URL, raw_transcript=text)


def editor(requests, fail=None, **options):
    def respond(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert payload['store'] is False
        assert payload['reasoning_effort'] == 'none'
        assert payload['response_format']['json_schema']['strict']
        if payload['model'] == fail:
            return httpx.Response(503)
        if payload['response_format']['json_schema']['name'] == 'decision':
            obj = {'kind':'guia', 'category':'Oficinas'}
        else:
            obj = {'title':'# Um roteiro', 'summary':'Objetivo da aula.', 'category':'Diversos',
                   'topics':[{'heading':'## Materiais', 'points':['- Papel', 'Papel', 'None']},
                             {'heading':'Sem pontos', 'points':[]}],
                   'actions':['# Preparar a mesa'], 'quotes':['Frase original.', 'Texto inventado'],
                   'tags':['Teste', '#teste'], 'concepts':['Papel vegetal', 'Papel vegetal']}
        return httpx.Response(200, json={'choices':[{'message':{'content':json.dumps(obj)}, 'finish_reason':'stop'}]})
    return LLMNoteFormatter('openai', 'gpt-6.1-terra', 'fake', decision_model='gpt-6-luna',
                            client=httpx.Client(transport=httpx.MockTransport(respond)), **options)


def test_luna_routes_long_note_and_terra_returns_content_only():
    calls = []
    source = video('Frase original. ' + 'Uma instrução útil. ' * 500 + 'Último ponto.')
    draft = editor(calls, max_input_chars=5000).format(source, ['Oficinas'])
    assert [c['model'] for c in calls] == ['gpt-6-luna', 'gpt-6.1-terra']
    assert draft.category == 'Oficinas' and draft.decision_used == 'gpt-6-luna'
    assert 'pré-requisitos' in calls[1]['messages'][0]['content']
    assert all('Último ponto.' in c['messages'][1]['content'] for c in calls)
    assert draft.excerpted and draft.raw_content == source.raw_transcript
    doc = render_obsidian_markdown(draft)
    assert 'Síntese parcial' in doc and doc.count('\n# ') == 1
    assert doc.count('- Papel\n') == 1 and '## Sem pontos' not in doc and '- None' not in doc
    assert '## Materiais' in doc and '## Ações práticas' in doc and '## Resumo' in doc
    assert 'Texto inventado' not in doc and '> Frase original.' in doc
    assert doc.count('[[Papel vegetal]]') == 1
    assert doc.count(source.raw_transcript) == 1


def test_short_note_needs_only_luna_and_no_category_expansion():
    calls = []
    draft = editor(calls, allow_new_categories=False).format(video('Texto curto.'), ['Oficinas'])
    assert len(calls) == 1 and calls[0]['model'] == 'gpt-6-luna'
    assert draft.formatted_by == 'openai:gpt-6-luna' and draft.category == 'General'
    assert '## Citações' not in render_obsidian_markdown(draft)


def test_unavailable_classifier_still_generates_note():
    calls = []
    draft = editor(calls, fail='gpt-6-luna').format(video('Aula longa. ' * 200))
    assert draft.formatted_by == 'openai:gpt-6.1-terra' and not draft.decision_used


def test_unavailable_editor_keeps_complete_source_once_and_signals_fallback():
    original = 'Aula sem formatação. ' * 200
    draft = editor([], fail='gpt-6.1-terra').format(video(original))
    assert draft.formatted_by == 'deterministic'
    for include in (False, True):
        note = render_obsidian_markdown(draft, include)
        assert 'Captura local' in note and note.count(original) == 1
        assert '## Ações práticas' not in note and '- None' not in note


def test_transcript_button_reads_exact_job_without_new_capture(tmp_path, monkeypatch):
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_DIR', str(tmp_path))
    config = AppSettings()
    config.obsidian.vault_path = str(tmp_path)
    store = SettingsStore(tmp_path)
    store.save(config)
    secrets = SecretStore(tmp_path)
    jobs = JobStore(tmp_path)
    originals = ['Original <1> e &amp; não é resumo.', 'Segunda versão.']
    captures = []
    for i, original in enumerate(originals):
        note = tmp_path / f'note_{i}.md'
        note.write_text(render_obsidian_markdown(DeterministicFormatter().format(video(original))), encoding='utf-8')
        captures.append(jobs.create_job(CaptureJob(url=URL, trigger='hotkey', trigger_key='F9', saved_path=str(note),
            storage_id='obsidian', transcription_used='captions', source_type='youtube', status='completed')))
    pipeline = CapturePipeline(config, secrets, jobs)
    try:
        with TestClient(create_app(pipeline, store, secrets, jobs), base_url=ORIGIN) as client:
            for i, job in enumerate(captures):
                path = f'/api/jobs/{job.id}/transcript'
                for origin in [ORIGIN, EXTENSION]:
                    r = client.get(path, headers={'Origin':origin})
                    assert r.status_code == 200 and r.json()['text'] == originals[i]
                    assert r.headers['cache-control'] == 'no-store'
                for origin in ['https://example.org', 'chrome-extension://unrelated']:
                    assert client.get(path, headers={'Origin':origin}).status_code == 403
            assert client.get('/api/jobs/nonexistent/transcript').status_code == 404
            assert client.post('/api/transcript', headers={'Origin':EXTENSION}, json={'url':URL,'mode':'audio'}).status_code == 403
            assert len(jobs.list_jobs()) == 2
            assert originals[0] not in client.get('/api/jobs').text
    finally:
        pipeline.shutdown()


def test_reel_copy_excludes_caption_and_unconfirmed_text(tmp_path):
    config = AppSettings()
    config.obsidian.vault_path = str(tmp_path)
    url = 'https://instagram.com/reel/aBc/'
    source = ScrapedSource(url=url,canonical_url=url,source_type='instagram',title='Reel',
                           text='Descrição do post',raw_transcript='Só a fala.')
    path = tmp_path / 'reel.md'
    path.write_text(render_obsidian_markdown(DeterministicFormatter().format(source)), encoding='utf-8')
    job = CaptureJob(url=url, status='completed', source_type='instagram', storage_id='obsidian',
                     transcription_used='openai', saved_path=str(path))
    assert job_transcript(job, config).text == 'Só a fala.'
    job.transcription_used = None
    assert job_transcript(job, config) is None


def test_gpt_transcribe_uses_multiple_language_field(tmp_path):
    def handler(request):
        assert b'name="languages[]"' in request.content and b'name="language"' not in request.content
        return httpx.Response(200, json={'text':'Fala.', 'languages':[{'code':'pt'}]})
    audio = tmp_path / 'audio.mp3'
    audio.write_bytes(b'audio')
    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = OpenAITranscriptionProvider('fake', client=client).transcribe(audio, 'pt')
    assert result.language == 'pt' and result.text == 'Fala.'

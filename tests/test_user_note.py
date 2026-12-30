import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from brain_scrap import AppSettings, CapturePipeline, JobStore, SecretStore, SettingsStore
from brain_scrap.curation import Note, render as curate_render
from brain_scrap.desktop.server import create_app
from brain_scrap.formatter import (
    DeterministicFormatter,
    clean_user_note_deterministic,
    format_user_note,
    render_obsidian_markdown,
)
from brain_scrap.models import CaptureJob, JobStatus, NoteDraft, ScrapedSource, SourceType


def test_format_user_note_empty_and_whitespace(tmp_path):
    settings = AppSettings()
    secrets = SecretStore(tmp_path)
    assert format_user_note(None, settings, secrets) == ''
    assert format_user_note('', settings, secrets) == ''
    assert format_user_note('   \n\t  ', settings, secrets) == ''


def test_format_user_note_openai_mock_corrects_and_formats(tmp_path, monkeypatch):
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY', 'test-openai-key')
    settings = AppSettings()
    settings.formatter.provider = 'openai'
    settings.formatter.decision_model = 'gpt-6-luna'
    secrets = SecretStore(tmp_path)
    seen = []

    def handler(request):
        payload = json.loads(request.content)
        seen.append((str(request.url), dict(request.headers), payload))
        return httpx.Response(
            200,
            json={
                'choices': [
                    {
                        'message': {
                            'content': '```markdown\nIdeia importante para testar na landing page.\n\n- Revisar título\n- Medir conversão\n```'
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = format_user_note(
        'ideia inportante pra testar na landing page\n* revisar titulo\n* medir conversao',
        settings,
        secrets,
        client=client,
    )
    assert result == 'Ideia importante para testar na landing page.\n\n- Revisar título\n- Medir conversão'
    assert len(seen) == 1
    url, headers, payload = seen[0]
    assert url.endswith('/chat/completions')
    assert headers['authorization'] == 'Bearer test-openai-key'
    assert payload['model'] == 'gpt-6-luna'
    assert payload['store'] is False
    assert payload['reasoning_effort'] == 'none'
    assert '<nota_usuario>' in payload['messages'][1]['content']


def test_format_user_note_gemini_mock(tmp_path, monkeypatch):
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_GEMINI_API_KEY', 'test-gemini-key')
    settings = AppSettings()
    settings.formatter.provider = 'gemini'
    settings.formatter.model = 'gemini-2.0-flash'
    secrets = SecretStore(tmp_path)

    def handler(request):
        assert request.headers['x-goog-api-key'] == 'test-gemini-key'
        assert '/models/gemini-2.0-flash:generateContent' in str(request.url)
        return httpx.Response(
            200,
            json={'candidates': [{'content': {'parts': [{'text': 'Anotação corrigida com sucesso.'}]}}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = format_user_note('anotacao corrigida com suceso', settings, secrets, client=client)
    assert result == 'Anotação corrigida com sucesso.'


def test_format_user_note_fallback_without_key_and_on_error(tmp_path, monkeypatch):
    for name in ('OPENAI_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GROQ_API_KEY', 'OPENROUTER_API_KEY'):
        monkeypatch.delenv(name, raising=False)
    settings = AppSettings()
    secrets = SecretStore(tmp_path)

    # Without API key: no network request attempted, deterministic cleanup preserves paragraphs and lists.
    def fail_if_called(request):
        pytest.fail('Network call should not happen without API key')

    no_key_client = httpx.Client(transport=httpx.MockTransport(fail_if_called))
    raw = '  Primeira   linha  ,  com espaço .\n\n\n•  item um\n* item dois  '
    cleaned = format_user_note(raw, settings, secrets, client=no_key_client)
    assert cleaned == 'Primeira linha, com espaço.\n\n- item um\n- item dois'
    assert cleaned == clean_user_note_deterministic(raw)

    # With API key, network error or empty response falls back safely without raising.
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY', 'fake-key')

    def error_handler(request):
        raise httpx.ConnectTimeout('timed out')

    err_client = httpx.Client(transport=httpx.MockTransport(error_handler))
    assert format_user_note(raw, settings, secrets, client=err_client) == cleaned

    empty_client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={'choices': [{'message': {'content': '   '}}]}))
    )
    assert format_user_note(raw, settings, secrets, client=empty_client) == cleaned


def test_render_obsidian_markdown_places_user_note_at_top_and_sanitizes():
    draft = NoteDraft(
        title='Guia de testes',
        category='Marketing',
        summary='Resumo principal da fonte.',
        key_insights=['Insight 1'],
        source_metadata={'url': 'https://example.com/guia', 'canonical_url': 'https://example.com/guia', 'source_type': 'web'},
        raw_content='Texto original da fonte.',
        formatted_by='openai:gpt-6.1-terra',
        user_note='Aplicar no próximo lançamento.\n\n- Item A\n- Item B\n\n## Subtítulo interno\n<details>hack</details>',
    )
    md = render_obsidian_markdown(draft, include_raw=True)
    assert '## Nota pessoal' in md
    assert md.index('> [!info] Fonte') < md.index('## Nota pessoal') < md.index('## Resumo')
    assert '- Item A\n- Item B' in md
    assert '### Subtítulo interno' in md
    assert '&lt;details&gt;hack&lt;/details&gt;' in md
    assert md.count('<details>') == 1

    # Deterministic draft also includes Nota pessoal before Conteúdo original / Prévia.
    det = NoteDraft(
        title='Sem IA',
        raw_content='Texto local',
        formatted_by='deterministic',
        user_note='Nota em modo local.',
    )
    det_md = render_obsidian_markdown(det, include_raw=False)
    assert det_md.index('> [!info] Captura local') < det_md.index('## Nota pessoal') < det_md.index('## Conteúdo original')

    # Without user_note, section is omitted.
    no_note = render_obsidian_markdown(NoteDraft(title='Sem nota', summary='Resumo', raw_content='x', formatted_by='openai:m'))
    assert '## Nota pessoal' not in no_note


def test_curation_render_preserves_user_note_when_sparse():
    draft = NoteDraft(
        title='Post curto',
        category='Marketing',
        summary='Resumo gerado de uma fonte muito curta.',
        source_metadata={'url': 'https://x.com/u/status/1', 'canonical_url': 'https://x.com/u/status/1', 'source_type': 'x_post'},
        raw_content='top viral hooks right now',
        formatted_by='openai:gpt-6-luna',
        user_note='Quero testar essa abordagem na abertura do vídeo.\n\n- Gancho direto\n- Prova visual',
    )
    md = render_obsidian_markdown(draft, include_raw=True)
    parsed = Note.parse(Path('Post curto.md'), md)
    assert parsed is not None
    curated = curate_render(parsed, [], 'Marketing')
    assert '> [!info] Pista' in curated
    assert '## Resumo' not in curated
    assert '## Nota pessoal' in curated
    assert 'Quero testar essa abordagem na abertura do vídeo.' in curated
    assert '- Gancho direto\n- Prova visual' in curated
    assert curated.index('> [!info] Pista') < curated.index('## Nota pessoal') < curated.index('<details>')

    # Also verify sparse note without <details> appendix preserves Nota pessoal before Conteúdo original.
    parsed_no_appendix = Note(
        Path('Curto.md'),
        dict(title='Curto', canonical_url='https://example.com/curto', source_type='web', tags=[]),
        '# Curto\n\n## Nota pessoal\n\nMinha anotação essencial.\n\n## Resumo\n\nDescartável',
        '',
        'texto bem curto',
    )
    curated_no_app = curate_render(parsed_no_appendix, [], 'Geral')
    assert '## Resumo' not in curated_no_app
    assert '## Nota pessoal' in curated_no_app
    assert 'Minha anotação essencial.' in curated_no_app
    assert curated_no_app.index('## Nota pessoal') < curated_no_app.index('## Conteúdo original')


def test_api_capture_and_visible_page_persist_formatted_user_note(tmp_path, monkeypatch):
    vault = tmp_path / 'vault'
    vault.mkdir()
    settings = AppSettings()
    settings.obsidian.vault_path = str(vault)
    settings_store = SettingsStore(tmp_path / 'config')
    settings_store.save(settings)
    secrets = SecretStore(tmp_path / 'secrets')
    jobs = JobStore(tmp_path / 'db')

    monkeypatch.setattr(
        'brain_scrap.pipeline.format_user_note',
        lambda raw, cfg, sec: f'Corrigida: {raw.strip()}',
    )

    def scrape(url):
        return ScrapedSource(
            url=url,
            canonical_url=url,
            source_type=SourceType.web,
            title='Artigo de Produto',
            text='Conteúdo suficientemente longo sobre arquitetura de produto e experimentos em landing pages para sustentar uma síntese confiável no cofre.',
        )

    pipeline = CapturePipeline(
        settings_store,
        secrets,
        jobs,
        scraper_router=SimpleNamespace(scrape=scrape),
        formatter=DeterministicFormatter(),
    )
    try:
        client = TestClient(create_app(pipeline, settings_store, secrets, jobs))

        resp = client.post(
            '/api/capture',
            json={
                'url': 'https://example.com/produto',
                'trigger': 'extension',
                'note': 'revisar funil de ativacao',
            },
        )
        assert resp.status_code == 200
        job_id = resp.json()['id']

        resp_visible = client.post(
            '/api/capture-visible-page',
            json={
                'url': 'https://example.com/privado',
                'title': 'Página Privada',
                'text': 'Texto visível da aba aberta no navegador para salvar no cofre.',
                'note': 'comparar com nossa pagina atual',
            },
        )
        assert resp_visible.status_code == 200
        visible_id = resp_visible.json()['id']

        pipeline.shutdown()

        saved_job = jobs.get_job(job_id)
        assert saved_job.status == JobStatus.completed, saved_job.error
        assert saved_job.user_note == 'Corrigida: revisar funil de ativacao'
        md = Path(saved_job.saved_path).read_text(encoding='utf-8')
        assert '## Nota pessoal' in md
        assert 'Corrigida: revisar funil de ativacao' in md

        visible_job = jobs.get_job(visible_id)
        assert visible_job.status == JobStatus.completed, visible_job.error
        assert visible_job.user_note == 'Corrigida: comparar com nossa pagina atual'
        visible_md = Path(visible_job.saved_path).read_text(encoding='utf-8')
        assert '## Nota pessoal' in visible_md
        assert 'Corrigida: comparar com nossa pagina atual' in visible_md
        assert 'Texto visível da aba aberta' in visible_md

        # API /api/jobs exposes user_note and dashboard JS escapes it safely.
        listed = {item['id']: item for item in client.get('/api/jobs').json()}
        assert listed[job_id]['user_note'] == 'Corrigida: revisar funil de ativacao'
        assert listed[visible_id]['user_note'] == 'Corrigida: comparar com nossa pagina atual'

        app_js = client.get('/static/app.js').text
        styles_css = client.get('/static/styles.css').text
        assert 'j.user_note' in app_js and 'escapeHTML' in app_js
        assert '.user-note' in styles_css
    finally:
        pipeline.shutdown()


def test_duplicate_url_with_note_appends_to_existing_markdown_without_overwriting(tmp_path, monkeypatch):
    vault = tmp_path / 'vault'
    vault.mkdir()
    settings = AppSettings()
    settings.obsidian.vault_path = str(vault)
    secrets = SecretStore(tmp_path / 'secrets')
    jobs = JobStore(tmp_path / 'db')

    monkeypatch.setattr(
        'brain_scrap.pipeline.format_user_note',
        lambda raw, cfg, sec: f'[IA] {raw.strip()}',
    )

    calls = {'scrape': 0, 'format': 0}
    url = 'https://example.com/duplicado'
    source_text = (
        'Campanhas de anúncios precisam de testes claros de criativos e acompanhamento diário '
        'das métricas de conversão antes de escalar o orçamento.'
    )

    class CountingRouter:
        def scrape(self, target_url):
            calls['scrape'] += 1
            return ScrapedSource(
                url=target_url,
                canonical_url=target_url,
                source_type=SourceType.web,
                title='Testes de criativos',
                text=source_text,
            )

    class CountingFormatter:
        def format(self, source, existing_categories=None):
            calls['format'] += 1
            return NoteDraft(
                title=source.title,
                category='Marketing',
                summary='Resumo sobre testes de criativos e conversão.',
                tags=['Criativos'],
                raw_content=source.text,
                source_metadata={'url': source.url, 'canonical_url': source.canonical_url, 'source_type': 'web'},
                formatted_by='openai:gpt-6.1-terra',
            )

    pipeline = CapturePipeline(settings, secrets, jobs, CountingRouter(), formatter=CountingFormatter())
    try:
        # 1. First capture without note.
        first = pipeline.capture_url(url)
        assert first.status == JobStatus.completed
        assert first.user_note is None
        assert calls == {'scrape': 1, 'format': 1}
        note_path = Path(first.saved_path)
        initial_md = note_path.read_text(encoding='utf-8')
        assert '## Nota pessoal' not in initial_md
        assert 'Resumo sobre testes de criativos' in initial_md

        # 2. Duplicate without note keeps duplicate_skipped behavior.
        dup_no_note = pipeline.capture_url(url)
        assert dup_no_note.status == JobStatus.completed
        assert dup_no_note.stage_message == 'duplicate_skipped'
        assert dup_no_note.user_note is None
        assert note_path.read_text(encoding='utf-8') == initial_md
        assert calls == {'scrape': 1, 'format': 1}

        # 3. Duplicate WITH note formats and inserts ## Nota pessoal without re-scraping or overwriting.
        dup_with_note = pipeline.capture_url(url, note='testar essa ideia na campanha de maio')
        assert dup_with_note.status == JobStatus.completed
        assert dup_with_note.stage_message == 'note_appended'
        assert dup_with_note.saved_path == first.saved_path
        assert dup_with_note.user_note == '[IA] testar essa ideia na campanha de maio'
        assert jobs.get_job(dup_with_note.id).user_note == '[IA] testar essa ideia na campanha de maio'
        assert calls == {'scrape': 1, 'format': 1}

        after_first_note = note_path.read_text(encoding='utf-8')
        assert '## Nota pessoal' in after_first_note
        assert '[IA] testar essa ideia na campanha de maio' in after_first_note
        assert 'Resumo sobre testes de criativos' in after_first_note
        assert source_text in after_first_note
        assert after_first_note.index('## Nota pessoal') < after_first_note.index('## Resumo')

        # 4. Another duplicate WITH a second note appends under ## Nota pessoal without losing the first note.
        dup_second_note = pipeline.capture_url(url, note='lembrar de validar o ctr tambem')
        assert dup_second_note.status == JobStatus.completed
        assert dup_second_note.stage_message == 'note_appended'
        assert dup_second_note.user_note == '[IA] lembrar de validar o ctr tambem'
        assert calls == {'scrape': 1, 'format': 1}

        after_second_note = note_path.read_text(encoding='utf-8')
        assert after_second_note.count('## Nota pessoal') == 1
        assert '[IA] testar essa ideia na campanha de maio' in after_second_note
        assert '[IA] lembrar de validar o ctr tambem' in after_second_note
        assert 'Resumo sobre testes de criativos' in after_second_note
        assert after_second_note.index('[IA] testar essa ideia na campanha de maio') < after_second_note.index(
            '[IA] lembrar de validar o ctr tambem'
        )
        assert after_second_note.index('[IA] lembrar de validar o ctr tambem') < after_second_note.index('## Resumo')
    finally:
        pipeline.shutdown()


def test_legacy_job_payload_without_user_note_deserializes():
    legacy = CaptureJob(url='https://example.com/old')
    raw = json.loads(legacy.model_dump_json())
    raw.pop('user_note', None)
    loaded = CaptureJob.model_validate_json(json.dumps(raw))
    assert loaded.user_note is None


def test_add_note_to_existing_completed_job_via_api(tmp_path, monkeypatch):
    vault = tmp_path / 'vault'
    vault.mkdir()
    settings = AppSettings()
    settings.obsidian.vault_path = str(vault)
    settings_store = SettingsStore(tmp_path / 'config')
    settings_store.save(settings)
    secrets = SecretStore(tmp_path / 'secrets')
    jobs = JobStore(tmp_path / 'db')

    monkeypatch.setattr(
        'brain_scrap.pipeline.format_user_note',
        lambda raw, cfg, sec: f'[Corrigida] {raw.strip()}',
    )

    source_text = (
        'Estratégias de retenção em SaaS dependem de onboarding claro, ativação rápida '
        'e acompanhamento constante das coortes de uso.'
    )

    def scrape(url):
        return ScrapedSource(
            url=url,
            canonical_url=url,
            source_type=SourceType.web,
            title='Retenção em SaaS',
            text=source_text,
        )

    class SimpleFormatter:
        def format(self, source, existing_categories=None):
            return NoteDraft(
                title=source.title,
                category='Produto',
                summary='Resumo sobre onboarding e retenção em SaaS.',
                tags=['Produto'],
                raw_content=source.text,
                source_metadata={'url': source.url, 'canonical_url': source.canonical_url, 'source_type': 'web'},
                formatted_by='openai:gpt-6.1-terra',
            )

    pipeline = CapturePipeline(
        settings_store,
        secrets,
        jobs,
        scraper_router=SimpleNamespace(scrape=scrape),
        formatter=SimpleFormatter(),
    )
    notified = []
    pipeline.add_listener(lambda j: notified.append((j.id, j.user_note)))
    try:
        completed = pipeline.capture_url('https://example.com/retencao')
        assert completed.status == JobStatus.completed
        assert completed.user_note is None
        note_path = Path(completed.saved_path)
        assert '## Nota pessoal' not in note_path.read_text(encoding='utf-8')
        notified.clear()

        client = TestClient(create_app(pipeline, settings_store, secrets, jobs))

        # 1st note on existing completed capture.
        first_resp = client.post(
            f'/api/jobs/{completed.id}/note',
            json={'note': 'revisar etapa de ativacao no nosso fluxo'},
        )
        assert first_resp.status_code == 200
        first_data = first_resp.json()
        assert first_data['id'] == completed.id
        assert first_data['user_note'] == '[Corrigida] revisar etapa de ativacao no nosso fluxo'

        md_after_first = note_path.read_text(encoding='utf-8')
        assert '## Nota pessoal' in md_after_first
        assert '[Corrigida] revisar etapa de ativacao no nosso fluxo' in md_after_first
        assert 'Resumo sobre onboarding e retenção em SaaS.' in md_after_first
        assert source_text in md_after_first
        assert md_after_first.index('## Nota pessoal') < md_after_first.index('## Resumo')

        # 2nd note on the same completed capture appends without overwriting.
        second_resp = client.post(
            f'/api/jobs/{completed.id}/note',
            json={'note': 'medir taxa de retorno apos 7 dias'},
        )
        assert second_resp.status_code == 200
        expected_combined = (
            '[Corrigida] revisar etapa de ativacao no nosso fluxo\n\n'
            '[Corrigida] medir taxa de retorno apos 7 dias'
        )
        assert second_resp.json()['user_note'] == expected_combined

        md_after_second = note_path.read_text(encoding='utf-8')
        assert md_after_second.count('## Nota pessoal') == 1
        assert '[Corrigida] revisar etapa de ativacao no nosso fluxo' in md_after_second
        assert '[Corrigida] medir taxa de retorno apos 7 dias' in md_after_second
        assert 'Resumo sobre onboarding e retenção em SaaS.' in md_after_second
        assert md_after_second.index('revisar etapa de ativacao') < md_after_second.index('medir taxa de retorno')

        # Persisted in GET /api/jobs and broadcast to SSE listeners.
        listed = {item['id']: item for item in client.get('/api/jobs').json()}
        assert listed[completed.id]['user_note'] == expected_combined
        assert notified == [
            (completed.id, '[Corrigida] revisar etapa de ativacao no nosso fluxo'),
            (completed.id, expected_combined),
        ]

        # Dashboard static assets expose inline add-note UI safely.
        app_js = client.get('/static/app.js').text
        styles_css = client.get('/static/styles.css').text
        assert 'data-add-note' in app_js and 'data-note-form' in app_js and "+ '/note'" in app_js
        assert '.note-form' in styles_css
    finally:
        pipeline.shutdown()


def test_add_note_to_job_validation_and_error_responses(tmp_path):
    vault = tmp_path / 'vault'
    vault.mkdir()
    settings = AppSettings()
    settings.obsidian.vault_path = str(vault)
    settings_store = SettingsStore(tmp_path / 'config')
    settings_store.save(settings)
    secrets = SecretStore(tmp_path / 'secrets')
    jobs = JobStore(tmp_path / 'db')
    pipeline = CapturePipeline(settings_store, secrets, jobs)
    try:
        client = TestClient(create_app(pipeline, settings_store, secrets, jobs))

        # Empty / whitespace note -> 400.
        assert client.post('/api/jobs/any-id/note', json={'note': '   \n\t '}).status_code == 400

        # Non-existent job -> 404.
        assert client.post('/api/jobs/does-not-exist/note', json={'note': 'Minha nota'}).status_code == 404

        # Job not completed -> 400.
        queued = jobs.create_job(CaptureJob(url='https://example.com/queued', status=JobStatus.queued))
        assert client.post(f'/api/jobs/{queued.id}/note', json={'note': 'Minha nota'}).status_code == 400

        failed = jobs.create_job(CaptureJob(url='https://example.com/failed', status=JobStatus.failed))
        assert client.post(f'/api/jobs/{failed.id}/note', json={'note': 'Minha nota'}).status_code == 400

        # Completed job without existing file on disk -> 400.
        missing_file = jobs.create_job(
            CaptureJob(
                url='https://example.com/missing',
                status=JobStatus.completed,
                storage_id='obsidian',
                saved_path=str(vault / 'Domain' / 'nao-existe.md'),
            )
        )
        assert client.post(f'/api/jobs/{missing_file.id}/note', json={'note': 'Minha nota'}).status_code == 400
    finally:
        pipeline.shutdown()


def test_history_notes_api_retry_and_recovery(tmp_path, monkeypatch):
    from uuid import uuid4
    from brain_scrap.storage import curated
    vault = tmp_path / 'vault'; root = vault / 'Domain'; root.mkdir(parents=True)
    (vault / 'Projetos').mkdir(); (vault / 'Projetos' / 'Atlas.md').write_text('Projeto', encoding='utf-8')
    scrap = root / 'fonte.md'; scrap.write_text('---\ntitle: Fonte\n---\n\nTexto original\n', encoding='utf-8')
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); secrets = SecretStore(tmp_path)
    job = CaptureJob(url='https://example.org', status=JobStatus.completed, saved_path=str(scrap), storage_id='obsidian')
    jobs.create_job(job)
    pipeline = CapturePipeline(SettingsStore(tmp_path), secrets, jobs)
    monkeypatch.setattr(pipeline, '_format_user_note', lambda value, settings: 'Formatado: ' + value)
    client = TestClient(create_app(pipeline, SettingsStore(tmp_path), secrets, jobs))
    first, second = str(uuid4()), str(uuid4())
    original = curated.append_user_note
    def fail_once(*args, **kwargs):
        monkeypatch.setattr(curated, 'append_user_note', original)
        raise OSError('falha simulada')
    monkeypatch.setattr(curated, 'append_user_note', fail_once)
    payload = {'note': 'Ideia Atlas', 'submission_id': first}
    assert client.post(f'/api/jobs/{job.id}/note', json=payload).status_code == 400
    thought = next((vault / 'thoughts').glob('*.md'))
    with thought.open('a', encoding='utf-8') as stream: stream.write('\nEdição preservada\n')
    assert client.post(f'/api/jobs/{job.id}/note', json=payload).status_code == 200
    assert 'Edição preservada' in thought.read_text(encoding='utf-8')
    assert client.post(f'/api/jobs/{job.id}/note', json=payload).status_code == 200
    finish = jobs.finish_scrap_note
    monkeypatch.setattr(jobs, 'finish_scrap_note', lambda *args: (_ for _ in ()).throw(OSError('falha no recibo')))
    second_payload = {'note':'Outra Atlas', 'submission_id':second}
    assert client.post(f'/api/jobs/{job.id}/note', json=second_payload).status_code == 400
    monkeypatch.setattr(jobs, 'finish_scrap_note', finish)
    restarted_jobs = JobStore(tmp_path)
    restarted_pipeline = CapturePipeline(SettingsStore(tmp_path), secrets, restarted_jobs)
    monkeypatch.setattr(restarted_pipeline, '_format_user_note', lambda *_: pytest.fail('Não deve formatar novamente'))
    client = TestClient(create_app(restarted_pipeline, SettingsStore(tmp_path), secrets, restarted_jobs))
    assert client.post(f'/api/jobs/{job.id}/note', json=second_payload).status_code == 200
    restarted_pipeline.shutdown()
    assert client.post(f'/api/jobs/{job.id}/note', json={'note':'Outro conteúdo', 'submission_id':first}).status_code == 409
    text = scrap.read_text(encoding='utf-8')
    assert text.count('Formatado: Ideia Atlas') == 1 and text.count('Formatado: Outra Atlas') == 1
    assert text.count('[[Projetos/Atlas]]') == 2 and text.count('[[thoughts/') == 2
    thoughts = list((vault / 'thoughts').glob('*.md'))
    assert len(thoughts) == 2 and all('[[Domain/fonte]]' in p.read_text(encoding='utf-8') for p in thoughts)
    assert any('Ideia Atlas' in p.read_text(encoding='utf-8') and 'Formatado:' not in p.read_text(encoding='utf-8') for p in thoughts)
    assert 'Texto original' in text
    pipeline.shutdown()


def test_dashboard_retries_lost_response_with_same_id(tmp_path, monkeypatch):
    import socket, threading, time
    import uvicorn
    from playwright.sync_api import sync_playwright, expect
    vault = tmp_path / 'vault'; root = vault / 'Domain'; root.mkdir(parents=True)
    scrap = root / 'fonte.md'; scrap.write_text('---\ntitle: Fonte\n---\n\nOriginal\n', encoding='utf-8')
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); secrets = SecretStore(tmp_path)
    job = CaptureJob(url='https://example.org/a', status=JobStatus.completed, saved_path=str(scrap), storage_id='obsidian')
    jobs.create_job(job)
    pipeline = CapturePipeline(SettingsStore(tmp_path), secrets, jobs)
    monkeypatch.setattr(pipeline, '_format_user_note', lambda n, _: n)
    app = create_app(pipeline, SettingsStore(tmp_path), secrets, jobs)
    sock = socket.socket(); sock.bind(('127.0.0.1', 0)); sock.listen(128); port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
    thread = threading.Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True); thread.start()
    requests = []
    try:
        for _ in range(100):
            if server.started: break
            time.sleep(.05)
        assert server.started
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='msedge', headless=True)
            page = browser.new_page()
            def intercept(route):
                requests.append(route.request.post_data_json)
                if len(requests) == 1:
                    route.fetch(); route.abort('failed')
                else: route.continue_()
            page.route('**/api/jobs/*/note', intercept)
            page.goto(f'http://127.0.0.1:{port}/')
            page.locator('[data-add-note]').click()
            page.locator('.note-form textarea').fill('Nota do painel')
            page.locator('.note-form button[type=submit]').click()
            expect(page.locator('.note-form-error')).not_to_be_empty()
            page.reload(); page.locator('[data-add-note]').click()
            expect(page.locator('.note-form textarea')).to_have_value('Nota do painel')
            page.locator('.note-form button[type=submit]').click()
            expect(page.locator('#notice')).to_contain_text('Nota pessoal adicionada')
            assert requests[0]['submission_id'] == requests[1]['submission_id']
            assert scrap.read_text(encoding='utf-8').splitlines().count('Nota do painel') == 1
            assert len(list((vault / 'thoughts').glob('*.md'))) == 1
            browser.close()
    finally:
        server.should_exit = True; thread.join(timeout=10); sock.close(); pipeline.shutdown()


def test_dashboard_recovers_failed_capture_text_and_resends(tmp_path, monkeypatch):
    import socket, threading, time
    from uuid import uuid4
    import uvicorn
    from playwright.sync_api import sync_playwright, expect
    vault = tmp_path / 'vault'; vault.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); secrets = SecretStore(tmp_path)
    url = 'https://example.org/reabrir'
    job = CaptureJob(url=url, trigger='extension-page', status=JobStatus.failed, error='Aba perdida')
    jobs.create_job(job); sid = str(uuid4())
    jobs.reserve_scrap_note(sid, job.id, str(vault.resolve()), 'Anotação recuperada')
    class Router:
        def scrape(self, _): return ScrapedSource(url=url, canonical_url=url, source_type=SourceType.web, title='Fonte', text='Conteúdo novo')
    pipeline = CapturePipeline(SettingsStore(tmp_path), secrets, jobs, scraper_router=Router(), formatter=DeterministicFormatter())
    monkeypatch.setattr(pipeline, '_format_user_note', lambda n, _: n)
    app = create_app(pipeline, SettingsStore(tmp_path), secrets, jobs)
    sock = socket.socket(); sock.bind(('127.0.0.1', 0)); sock.listen(128); port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
    thread = threading.Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True); thread.start()
    try:
        for _ in range(100):
            if server.started: break
            time.sleep(.05)
        assert server.started
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='msedge', headless=True)
            page = browser.new_page(); page.goto(f'http://127.0.0.1:{port}/')
            page.locator('[data-recover-note]').click()
            expect(page.locator('.user-note p')).to_have_text('Anotação recuperada')
            page.locator('[data-resend-note]').click()
            expect(page.locator('#notice')).to_contain_text('Captura reenviada')
            pipeline._executor.submit(lambda: None).result(15)
            for _ in range(100):
                if jobs.get_job(job.id).status == JobStatus.completed and not jobs.pending_scrap_notes(job.id): break
                time.sleep(.05)
            assert jobs.get_job(job.id).status == JobStatus.completed
            assert not jobs.pending_scrap_notes(job.id)
            assert len(list((vault / 'thoughts').glob('*.md'))) == 1
            browser.close()
    finally:
        server.should_exit = True; thread.join(timeout=10); sock.close(); pipeline.shutdown()

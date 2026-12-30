"""Reproductions from the independent review, all with disposable fixtures."""
import datetime as dt
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from brain_scrap import speciality
from brain_scrap.db import JobStore
from brain_scrap.desktop.speciality_api import speciality_router
from brain_scrap.obsidian_rag import ObsidianVaultRAG
from brain_scrap.speciality_reference import inventory
from brain_scrap.speciality_proposals import topic_proposals


MONDAY = dt.datetime(2026, 12, 21, 10)
MODEL = 'gpt-6.1-terra'
API = '/api/speciality-audition'


@pytest.fixture
def case(tmp_path, monkeypatch):
    vault = tmp_path / 'vault'
    (vault / 'Estudos').mkdir(parents=True)
    (vault / '.brain-scrap-fixture').touch()
    monkeypatch.setenv('BRAIN_SCRAP_SPECIALITY_TEST_ROOT', str(tmp_path))
    monkeypatch.setenv('BRAIN_SCRAP_SPECIALITY_SIMULATE_CODEX', '1')
    settings = SimpleNamespace(obsidian=SimpleNamespace(vault_path=str(vault)))
    jobs = JobStore(tmp_path / 'data')
    service = speciality.SpecialityService(SimpleNamespace(load=lambda: settings), jobs)
    _, key = service.vault()
    service.save_config(key, dict(includes=['Estudos'], excludes=[], enabled=True, inspect_links=True, revision=0))
    return SimpleNamespace(vault=vault, service=service, key=key, jobs=jobs)


def note(case, path, body):
    target = case.vault / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding='utf-8')
    return target


def reference(case):
    note(case, 'Estudos/Teclado.md', '# Teclado\n- Confira o foco visível no cenário inicial.')
    return case.service.create_topic(case.vault, case.key, uuid4().hex, 'Teclado', 'Aprender', ['teclado'], [])


def api_for(case):
    app = FastAPI()
    app.include_router(speciality_router(case.service))
    client = TestClient(app, base_url='http://localhost', client=('127.0.0.1', 50000))
    client.headers['X-Speciality-Session'] = client.get(API).json()['session']
    return client


def test_01_legacy_quick_chat_context_never_goes_to_provider(monkeypatch):
    import brain_scrap.quick_chat as chat

    captured = []
    monkeypatch.setattr(chat, 'resolve_quick_chat_provider', lambda *_: ('chatgpt', 'fixture', ''))
    monkeypatch.setattr(chat, '_ask_codex', lambda messages, **_: captured.append(messages) or 'ok')
    settings = secrets = SimpleNamespace()
    chat.ask_quick_chat_rich([
        {'role': 'user', 'content': 'Pergunta do contexto antigo'},
        {'role': 'assistant', 'content': 'Derivado sintético de uma resposta anterior.'},
        {'role': 'user', 'content': 'Continue.'},
    ], settings, secrets, enable_tools=False)
    assert captured.pop() == [{'role': 'user', 'content': 'Continue.'}]
    chat.ask_quick_chat_rich([
        {'role': 'user', 'content': 'Pergunta nova'},
        {'role': 'assistant', 'content': 'Resposta nova', 'privacy_version': chat.POLICY_VERSION},
        {'role': 'user', 'content': 'Continue.'},
    ], settings, secrets, enable_tools=False)
    assert [item['content'] for item in captured.pop()] == ['Pergunta nova', 'Resposta nova', 'Continue.']


def test_02_moved_derivative_is_filtered_in_text_links_and_embeddings(case, tmp_path):
    body = 'Transclusão ![[Derivado Sintético]], [[Apelido privado]] e [[Normal]].'
    note(case, 'Estudos/Entrada.md', '# Nota normal\n' + body)
    note(case, 'Estudos/Normal.md', '# Normal\nUma fonte comum com conteúdo.')
    received = []
    def embed(payload):
        received.extend(payload)
        return [[1, 0] for _ in payload]
    with ObsidianVaultRAG(case.vault, db_path=tmp_path / 'test.db', embed_fn=embed) as rag:
        rag.sync_index(embed=False)
        note(case, 'Movidos/Derivado Sintético.md',
             '---\nbrain_scrap: speciality-audition\naliases: [Apelido privado]\n---\n# Título privado\nFragmento.')
        raw = rag.read_note('Estudos/Entrada.md')
        assert 'Derivado Sintético' not in raw.content and 'Apelido privado' not in raw.content
        rag.sync_index(embed=True)
        raw = rag.read_note('Estudos/Entrada.md')
        assert [link.target_raw for link in raw.outgoing_links] == ['Normal']
        assert not any('Derivado Sintético' in payload or 'Apelido privado' in payload for payload in received)
        assert [link.target_raw for link in rag.get_note_links('Estudos/Entrada.md').outgoing_links] == ['Normal']


def test_03_scope_revocation_invalidates_prepared_authorization(case):
    topic = reference(case)
    service = case.service
    batch, _, _ = service.semantic_batch(topic['id'], MODEL)
    service.save_config(case.key, {**service.config(case.key), 'includes': [], 'enabled': False})
    with pytest.raises(speciality.SpecialityError) as denied:
        service.authorize_semantic(uuid4().hex, topic['id'], MODEL, batch['fingerprint'])
    assert denied.value.code == 'stale_revision'
    assert service.topic_view(case.vault, topic)['revision']['id'] == topic['revision']['id']
    with service.connection() as db:
        assert db.execute('SELECT count(*) FROM speciality_attempts').fetchone()[0] == 0


def test_04_unreadable_source_keeps_last_useful_revision(case):
    topic = reference(case)
    (case.vault / 'Estudos/Teclado.md').write_bytes(b'\xff')
    assert case.service.tick(MONDAY)['state'] == 'partial'
    current = case.service.status()['topics'][0]
    assert current['state'] == 'pending'
    assert current['revision'] == topic['revision']
    assert current['issues'][0]['path'] == 'Estudos/Teclado.md'
    note(case, 'Estudos/Teclado.md', '# Teclado\n- Verifique a ordem do foco no novo cenário.')
    assert case.service.tick(MONDAY)['state'] == 'ready'
    assert 'novo cenário' in case.service.status()['topics'][0]['revision']['content']['items'][0]['quote']


def test_05_moved_note_cannot_be_verified_with_broken_heading_or_block(case):
    origin, target = 'Estudos/B.md', 'Arquivo da curadoria/Estudos/B.md'
    body = '# Seção válida\n\n- Confira o foco no controle. ^evidencia-1\n'
    initial = note(case, origin, body)
    note(case, 'Estudos/A.md', body)
    case.service.tick(MONDAY)
    proposal = next(item for item in case.service.pending_proposals(case.key)
                    if item['kind'] == 'cleanup' and item['path'] == origin)
    assert case.service.cleanup_decision(proposal['id'], 'prepare')['state'] == 'prepared'
    (case.vault / target).parent.mkdir(parents=True)
    initial.rename(case.vault / target)
    for fragment in ['Secao que nao existe', '^bloco-inexistente']:
        note(case, 'Novo.md', f'[[{target[:-3]}#{fragment}]]')
        result = case.service.cleanup_decision(proposal['id'], 'verify')
        assert result['state'] == 'conflict' and any(fragment in error for error in result['issues'])
    note(case, 'Novo.md', f'[[{target[:-3]}#Seção válida]]\n[[{target[:-3]}#^evidencia-1]]')
    assert case.service.cleanup_decision(proposal['id'], 'verify')['state'] == 'archived'


def test_06_thought_entering_at_publication_boundary_cancels_semantic_result(case, monkeypatch):
    topic = reference(case)
    service = case.service
    batch, _, _ = service.semantic_batch(topic['id'], MODEL)
    publish = speciality.publish
    def thought_arrives(*args, **kwargs):
        case.jobs.enqueue_analysis('recent', 'vault', 'thought.md')
        assert service.dispatch.thought_pending()
        return publish(*args, **kwargs)
    monkeypatch.setattr(speciality, 'publish', thought_arrives)
    with pytest.raises(speciality.SpecialityError, match='prioridade'):
        service.authorize_semantic(uuid4().hex, topic['id'], MODEL, batch['fingerprint'])
    assert service.status()['topics'][0]['revision'] == topic['revision']


def test_07_101_notes_require_two_worker_ticks(case, monkeypatch):
    from brain_scrap import speciality_reference as reference_module
    for i in range(101):
        note(case, f'Estudos/T{i:03}.md', f'- Confira o indicador sintético {i} ao concluir.')
    parsed = []
    original = reference_module.parse_source
    def observe(path, *args):
        parsed.append(path)
        return original(path, *args)
    monkeypatch.setattr(reference_module, 'parse_source', observe)
    first = case.service.tick(MONDAY)
    assert len(parsed) == first['processed'] == 100
    assert first['scanned'] == 101 and first['remaining'] == 1 and first['state'] == 'queued'
    assert not first.get('report')
    second = case.service.tick(MONDAY)
    assert len(parsed) == second['processed'] == 101
    assert second['remaining'] == 0 and second['state'] == 'ready' and second['id'] == first['id']


def test_08_stable_partial_does_not_duplicate_reports_or_generations(case):
    topic = reference(case)
    note(case, 'Estudos/Inválida.md', '---\na: [')
    service = case.service
    first, second, third = [service.tick(MONDAY) for _ in range(3)]
    assert all(result['state'] == 'partial' for result in (first, second, third))
    assert first['report'] == second['report'] == third['report']
    assert len(list((case.vault / 'Speciality Audition/Relatórios').glob('*.md'))) == 1
    assert len(list((case.vault / 'Speciality Audition/Revisões' / topic['id']).glob('*.commit.md'))) <= 2


def test_09_manual_run_before_nine_does_not_wait_for_schedule(case):
    early = MONDAY.replace(hour=8)
    assert case.service.tick(early) is None
    requested = case.service.request_run(uuid4().hex, 'run', early)
    result = case.service.tick(early)
    assert result['id'] == requested['id']
    assert result['week'] == '2026-12-21' and result['state'] == 'ready'
    assert case.service.tick(MONDAY)['id'] == result['id']


def test_10_removed_embed_marks_panel_conflicted_and_keeps_saved_revision(case):
    topic = reference(case)
    path = case.vault / topic['path']
    path.write_text('# Texto pessoal\n', encoding='utf-8')
    view = case.service.status()['topics'][0]
    assert view['state'] == 'conflict'
    assert not view['uri'] and view['saved_uri']
    assert path.read_text(encoding='utf-8') == '# Texto pessoal\n'


def test_11_accept_must_match_the_persisted_suggestion(case):
    client = api_for(case)
    payload = dict(id=str(uuid4()), action='suggest', name='Tema A', purpose='Aprender', terms=['teclado'])
    assert client.post(API + '/decisions', json=payload).status_code == 201
    conflict = client.post(API + '/decisions', json={**payload, 'action': 'accept', 'name': 'Tema B'})
    assert conflict.status_code == 409 and not case.service.topics(case.key)
    accepted = client.post(API + '/decisions', json={**payload, 'action': 'accept'})
    assert accepted.status_code == 200 and accepted.json()['name'] == 'Tema A'
    assert client.post(API + '/decisions', json={**payload, 'action': 'accept'}).json()['id'] == accepted.json()['id']


def test_12_repeated_run_returns_200_with_same_cycle(case):
    client = api_for(case)
    payload = dict(id=str(uuid4()), action='run')
    first = client.post(API + '/runs', json=payload)
    repeat = client.post(API + '/runs', json=payload)
    assert (first.status_code, repeat.status_code) == (202, 200)
    assert first.json()['id'] == repeat.json()['id']


def test_13_same_four_techniques_are_not_a_new_theme(case):
    for i, section in enumerate(['Rótulos', 'Teclado', 'Validação', 'Envio']):
        note(case, f'Estudos/Formulários fictícios/F{i}.md',
             f'# Formulários acessíveis\n## {section}\n- Confira o comportamento do cenário {i} de formulário.')
    form = case.service.create_topic(case.vault, case.key, uuid4().hex, 'Formulários acessíveis',
                                     'Conferir acessibilidade', ['formulários'], [])
    assert len(form['revision']['content']['items']) == 4
    case.service.tick(MONDAY)
    assert not any(p['name'] == 'Formulários fictícios' for p in case.service.pending_proposals(case.key))
    for i in range(4):
        note(case, f'Estudos/Layout/L{i}.md',
             f'# Layout responsivo\n## Telas\n- Confira a grade {i} com largura estreita.\n'
             f'- Teste a grade {i} antes do lançamento.\n## Tipografia\n'
             f'- Limite a linha {i} no cartão.\n- Confira a fonte {i} na tela.')
    sources, _ = inventory(case.vault, ['Estudos'], [])
    assert any(p['name'] == 'Layout responsivo' for p in topic_proposals(sources, [form]))
    layout = {'id': 'layout', 'name': 'Layout responsivo', 'terms': ['grade', 'fonte'], 'pinned': [], 'parent': None}
    assert any(p['kind'] == 'split' and p['parent'] == 'layout' for p in topic_proposals(sources, [form, layout]))


@pytest.mark.parametrize('origin', [None, 'https://example.test', 'chrome-extension://other'])
def test_extension_suggestions_require_official_extension_origin(case, origin):
    client = api_for(case)
    headers = {'Origin': origin} if origin else {}
    response = client.post(API + '/extension', headers=headers)
    assert response.status_code == 403


def test_extension_suggestions_are_read_only_and_minimized(case):
    client = api_for(case)
    headers = {'Origin': 'chrome-extension://' + 'a' * 32}
    assert 'ainda não rodou' in client.post(API + '/extension', headers=headers).json()['message']
    case.service.request_run(uuid4().hex, 'stop', MONDAY)
    assert 'pausada' in client.post(API + '/extension', headers=headers).json()['message']
    case.service.request_run(uuid4().hex, 'resume', MONDAY)
    case.service.tick(MONDAY)
    assert 'quatro fontes distintas' in client.post(API + '/extension', headers=headers).json()['message']
    for index in range(4):
        note(case, f'Estudos/Layout responsivo/Grade {index}.md',
             f'# Layout responsivo\n## Telas\n- Confira a grade {index} com largura estreita.\n'
             f'## Tipografia\n- Limite o comprimento da linha {index} no cartão.')
    case.service.request_run(uuid4().hex, 'run', MONDAY)
    case.service.tick(MONDAY)
    before = case.service.pending_proposals(case.key)
    response = client.post(API + '/extension', headers=headers)
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    summary = response.json()
    assert set(summary) == {'suggestions', 'next_cursor', 'fixture', 'message'}
    card, = summary['suggestions']
    assert set(card) == {'kind', 'name', 'reason', 'subtopics', 'sources', 'evidence'}
    assert card['name'] == 'Layout responsivo'
    assert card['sources'] == 4
    assert all(set(item) == {'name', 'line'} for item in card['evidence'])
    assert 'Estudos/' not in response.text and 'largura estreita' not in response.text
    assert case.service.pending_proposals(case.key) == before
    assert client.get(API, headers=headers).status_code == 403
    config = case.service.config(case.key)
    case.service.save_config(case.key, {**config, 'excludes': ['Estudos/Layout responsivo']})
    assert client.get(API).json()['proposals'] == []
    hidden = client.post(API + '/extension', headers=headers).json()
    assert hidden['suggestions'] == [] and 'configuração atual' in hidden['message']
    config = case.service.config(case.key)
    case.service.save_config(case.key, {**config, 'includes': [], 'enabled': False})
    assert 'Escolha as pastas' in client.get(API).json()['suggestion_message']
    hidden = client.post(API + '/extension', headers=headers).json()
    assert hidden['suggestions'] == [] and 'Escolha as pastas' in hidden['message']

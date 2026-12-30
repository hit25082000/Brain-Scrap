from urllib.parse import urlencode
from uuid import uuid4

import pytest
from brain_scrap.codex_analysis import CodexAnalysis
from brain_scrap.speciality_encoder import local_encoder
from test_speciality_review import API, api_for, case, note, reference


GENERATE_WITH_FAKE_PROCESS = CodexAnalysis.generate
needs_encoder = pytest.mark.skipif(local_encoder() is None, reason='Requer o encoder local opcional.')


@needs_encoder
def test_title_only_creates_immediately_and_enriches_from_prose(case):
    note(case, 'Estudos/Entrega.md',
         'Antes da homologação, combine uma definição de pronto observável com o solicitante.')
    with api_for(case) as client:
        operation = {'id': str(uuid4()), 'action': 'create', 'name': 'Critérios de aceite'}
        response = client.post(API + '/decisions', json=operation)
        assert response.status_code == 201
        book = response.json()
        assert book['state'] == 'pending'
        assert (case.vault / 'Speciality Audition/Critérios de aceite.md').is_file()
        assert client.post(API + '/decisions', json=operation).json()['id'] == book['id']
        case.service.tick()
        detail = client.get(API + '/library/' + book['id']).json()
        assert [item['path'] for item in detail['items']] == ['Estudos/Entrega.md']


def test_incomplete_generation_can_resume_after_utc_date_changes(case, monkeypatch):
    from datetime import datetime, timezone

    import pytest
    from brain_scrap import speciality_reference as ref

    topic = {'id': 'interrupted', 'name': 'Retomada'}
    original = ref._exclusive

    def fail_before_receipt(vault, relative, value, **kwargs):
        if relative.endswith('.commit.md'):
            raise OSError('interrompido')
        return original(vault, relative, value, **kwargs)

    class DayOne(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 21, 23, 59, tzinfo=timezone.utc)

    class DayTwo(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 22, 0, 1, tzinfo=timezone.utc)

    monkeypatch.setattr(ref, 'datetime', DayOne)
    monkeypatch.setattr(ref, '_exclusive', fail_before_receipt)
    with pytest.raises(OSError, match='interrompido'):
        ref.publish(case.vault, topic, {'items': []})
    monkeypatch.setattr(ref, 'datetime', DayTwo)
    monkeypatch.setattr(ref, '_exclusive', original)
    committed = ref.publish(case.vault, topic, {'items': []})
    assert committed['content']['date'] == '2026-12-21'
    assert len(list((case.vault / committed['path']).parent.glob('*.commit.md'))) == 1


def test_library_filters_and_pages_before_loading_book_contents(case):
    existing = reference(case)
    with case.service.connection() as db:
        import json

        for index in range(27):
            identity = uuid4().hex
            name = f'Leitura {index:02}'
            book = {'id': identity, 'name': name, 'purpose': '', 'terms': [], 'pinned': []}
            db.execute('INSERT INTO speciality_topics VALUES (?,?,?,?)',
                       (case.key, identity, name.lower(), json.dumps(book)))
    with api_for(case) as client:
        first = client.get(API + '/library').json()
        assert len(first['books']) == 25
        next_page = client.get(API + '/library?' + urlencode({'cursor': first['next_cursor']})).json()
        assert len(next_page['books']) == 3
        found = client.get(API + '/library', params={'query': 'TEC'}).json()
        assert [book['id'] for book in found['books']] == [existing['id']]
        assert 'revision' not in found['books'][0]
        detail = client.get(API + '/library/' + existing['id']).json()
        assert detail['items'][0]['path'] == 'Estudos/Teclado.md'
        assert detail['items'][0]['uri'].startswith('obsidian://open?')
        note(case, 'Estudos/Teclado.md', 'Editada posteriormente.')
        changed = client.get(API + '/library/' + existing['id']).json()
        assert changed['items'][0]['state'] == 'changed'
        assert changed['items'][0]['uri'] is None


def test_library_and_dashboard_hide_revoked_source_data(case):
    existing = reference(case)
    with api_for(case) as client:
        revision = case.service.config(case.key)
        case.service.save_config(case.key, {**revision, 'excludes': ['Estudos']})
        detail = client.get(API + '/library/' + existing['id']).json()
        assert detail['items'] == []
        assert 'Estudos/Teclado.md' not in client.get(API).text


@needs_encoder
def test_discovery_from_different_titles_and_replays_interrupted_acceptance(case, monkeypatch):
    import pytest

    passages = (
        ('Pedido', 'Antes de desenvolver, combine uma definição de pronto verificável com quem solicitou.'),
        ('Pronto', 'As condições de aceite exigem um exemplo concreto antes de iniciar a implementação.'),
        ('Cenário', 'Um cenário de falha mostra se a aplicação trata entradas inválidas.'),
        ('Validação', 'Na homologação, confirme que a entrega atende aos exemplos acordados.'),
    )
    for name, passage in passages:
        note(case, f'Estudos/{name}.md', passage)
    note(case, 'Estudos/Cópia.md', passages[0][1])
    note(case, 'Estudos/Homônimo.md', 'O aceite do almoço é apenas uma menção incidental.')
    with api_for(case) as client:
        response = client.post(API + '/runs', json={'id': str(uuid4()), 'action': 'discover'})
        assert response.status_code == 202
        case.service.tick()
        books = client.get(API + '/library').json()['books']
        book, = books
        assert book['state'] == 'review'
        details = client.get(API + '/library/' + book['id']).json()
        assert details['source_total'] == 4
        assert details['uri'] is None
        assert 'Estudos/Homônimo.md' not in {item['path'] for item in details['items']}
        operation = {'id': str(uuid4()), 'action': 'accept', 'target': book['id'],
                     'fingerprint': details['fingerprint']}
        publish = case.service.apply_operation

        def interrupt(vault, key, op):
            from brain_scrap.speciality_reference import publish as write

            for entry in op['entries']:
                write(vault, entry['topic'], entry['generation']['content'], prepared=entry['generation'])
            raise RuntimeError('interrupção depois do recibo')

        monkeypatch.setattr(case.service, 'apply_operation', interrupt)
        with pytest.raises(RuntimeError, match='interrupção'):
            client.post(API + '/decisions', json=operation)
        monkeypatch.setattr(case.service, 'apply_operation', publish)
        assert client.post(API + '/decisions', json={**operation, 'id': str(uuid4())}).json()['state'] == 'accept'
        assert client.get(API + '/library/' + book['id']).json()['uri'].startswith('obsidian://open?')


def test_revocation_during_login_sends_no_content(case, monkeypatch):
    import io
    from types import SimpleNamespace

    import pytest
    from brain_scrap import codex_analysis
    from brain_scrap.speciality import SpecialityError

    monkeypatch.delenv('BRAIN_SCRAP_SPECIALITY_SIMULATE_CODEX')
    monkeypatch.setenv('BRAIN_SCRAP_SPECIALITY_AUTHORIZED_SYNTHETIC_CODEX', '1')
    note(case, 'Estudos/Exemplo.md', 'Antes de desenvolver, combine uma definição de pronto verificável.')
    case.service.request_run(uuid4().hex, 'discover')
    case.service.tick()
    identity = uuid4().hex
    batch = case.service.preview_discovery(identity)
    submitted = []

    def login(*args, **kwargs):
        config = case.service.config(case.key)
        case.service.save_config(case.key, {**config, 'excludes': ['Estudos']})
        return SimpleNamespace(returncode=0, stdout=b'Logged in using ChatGPT', stderr=b'')

    class Process:
        stdin = SimpleNamespace(write=submitted.append, close=lambda: None)
        stdout = io.StringIO()

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def poll(self):
            return 0

        def wait(self, timeout):
            return 0

    monkeypatch.setattr(codex_analysis, '_codex_binary', lambda: 'fictitious')
    monkeypatch.setattr(codex_analysis.subprocess, 'run', login)
    monkeypatch.setattr(codex_analysis.subprocess, 'Popen', lambda *args, **kwargs: Process())
    monkeypatch.setattr(codex_analysis.CodexAnalysis, 'generate', GENERATE_WITH_FAKE_PROCESS)
    with pytest.raises(SpecialityError, match='Envio bloqueado'):
        case.service.authorize_discovery(identity, batch['fingerprint'])
    assert submitted == []


@needs_encoder
def test_provisional_corrections_survive_acceptance_and_reindex(case):
    notes = {
        'Pedido': 'Antes de desenvolver, combine uma definição de pronto verificável com quem solicitou.',
        'Pronto': 'As condições de aceite exigem um exemplo concreto antes da implementação.',
        'Cenário': 'Um cenário de falha mostra se a aplicação trata entradas inválidas.',
        'Validação': 'Na homologação, confirme que a entrega atende aos exemplos acordados.',
    }
    for name, passage in notes.items():
        note(case, f'Estudos/{name}.md', passage)
    case.service.request_run(uuid4().hex, 'discover')
    case.service.tick()
    with api_for(case) as client:
        book, = client.get(API + '/library').json()['books']
        path = API + '/library/' + book['id']
        first = client.get(path).json()
        removed = first['items'][0]
        edit = {'id': str(uuid4()), 'action': 'correct', 'target': book['id'], 'choice': 'exclude',
                'source': removed['path'], 'source_revision': removed['revision'], 'fingerprint': first['fingerprint']}
        assert client.post(API + '/decisions', json=edit).status_code == 200
        note(case, 'Estudos/Nova.md', 'O roteiro do time inclui uma conferência conjunta do entregável.')
        search = client.get(path + '/sources', params={'query': 'Nova'}).json()
        candidate, = search['sources']
        client.post(API + '/decisions', json={**edit, 'id': str(uuid4()), 'choice': 'include',
                    'source': candidate['path'], 'source_revision': candidate['revision'],
                    'fingerprint': search['fingerprint']}).raise_for_status()
        provisional = client.get(path).json()
        assert provisional['uri'] is None
        assert client.post(API + '/decisions', json={**edit, 'id': str(uuid4())}).status_code == 409
        client.post(API + '/decisions', json={'id': str(uuid4()), 'action': 'accept', 'target': book['id'],
                    'fingerprint': provisional['fingerprint']}).raise_for_status()
        case.service.request_run(uuid4().hex, 'discover')
        case.service.tick()
        published = client.get(path).json()
        assert published['uri']
        assert 'Estudos/Nova.md' in {item['path'] for item in published['items']}
        assert removed['path'] not in {item['path'] for item in published['items']}

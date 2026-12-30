"""Regressions from the independent library review."""
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest

from brain_scrap.codex_analysis import CodexAnalysis
from test_speciality_review import API, api_for, case, note, reference


SUCCULENTS = (
    ('Agronomia/Rocha', 'Espere o substrato secar antes de irrigar suculentas em vasos.'),
    ('Horta/Pátio', 'Regue suculentas com pouca frequência e deixe a água escoar.'),
    ('Jardim/Recipiente', 'Misture areia grossa ao solo para favorecer a drenagem das suculentas.'),
    ('Paisagismo/Planejamento', 'Cultive suculentas em substrato poroso com perlita para evitar encharcamento.'),
)


def seed_proposal(case, subject='Papel artesanal'):
    for index in range(4):
        note(case, f'Estudos/{subject}/{index}.md', f'# {subject}\n## Fibras\n'
             f'- Separe as fibras do lote {index} antes de preparar a polpa.\n## Secagem\n'
             f'- Deixe o papel do lote {index} secar com boa circulação de ar.')


def decide(client, action, *, identity=None, **values):
    return client.post(API + '/decisions', json=dict(id=identity or str(uuid4()), action=action, **values))


def discover(case):
    case.service.request_run(uuid4().hex, 'discover')
    return case.service.tick()


def open_book(client, term):
    book = next(book for book in client.get(API + '/library').json()['books']
                if term.casefold() in book['name'].casefold())
    return client.get(API + '/library/' + book['id']).json()


def test_01_curadoria_fingerprint_is_required_and_bound_to_snapshot(case):
    seed_proposal(case)
    discover(case)
    with api_for(case) as client:
        card = next(p for p in client.get(API).json()['proposals'] if p['kind'] == 'topic')
        path = case.vault / 'Speciality Audition' / (card['name'] + '.md')
        for fingerprint in ('', 'wrong'):
            bad = decide(client, 'accept', target=card['id'], fingerprint=fingerprint)
            assert bad.status_code == 409 and not path.exists()
        detail = client.get(API + '/library/' + card['id']).json()
        assert card['fingerprint'] == detail['fingerprint']
        assert decide(client, 'accept', target=card['id'], fingerprint=card['fingerprint']).status_code == 200
        assert path.is_file()


def test_02_revoked_derived_title_and_previous_counters_are_hidden(case):
    seed_proposal(case)
    discover(case)
    with api_for(case) as client:
        detail = open_book(client, 'Papel artesanal')
        decide(client, 'accept', target=detail['id'], fingerprint=detail['fingerprint']).raise_for_status()
        revision = case.service.config(case.key)
        case.service.save_config(case.key, {**revision, 'excludes': ['Estudos']})
        assert client.get(API + '/library', params={'query': 'Papel'}).json()['books'] == []
        assert client.get(API + '/library/' + detail['id']).status_code == 404
        data = client.get(API).json()
        assert 'scanned' not in data['cycle'] and 'proposals' not in data['cycle']
        assert 'Papel artesanal' not in client.get(API).text
        assert (case.vault / 'Speciality Audition/Papel artesanal.md').is_file()


def test_04_explicitly_incidental_mention_does_not_become_a_citation(case):
    note(case, 'Estudos/Almoco.md', 'Não há critérios de aceite para o almoço; isso é apenas uma menção casual.')
    with api_for(case) as client:
        decide(client, 'create', name='Critérios de aceite').raise_for_status()
        case.service.tick()
        assert open_book(client, 'Critérios de aceite')['items'] == []


@pytest.mark.parametrize('passages,anchor', [
    (SUCCULENTS, 'suculentas'),
    ((
        ('Ilha/Rua', 'Abra o detector na antena para registrar morcegos quando saírem ao anoitecer.'),
        ('Vale/Livro', 'Ao cair da noite, monitore morcegos com gravação ultrassônica no lado de fora.'),
        ('Ponte/Fio', 'Salve as gravações de morcegos com data e geolocalização para conferir as espécies.'),
        ('Serra/Lata', 'Compare as frequências nos registros de morcegos e anote espécie e local no diário acústico.'),
    ), 'morcegos'),
    ((
        ('Doca/Aurora', 'Mantenha a fermentação do kefir em vidro limpo e deixe o frasco coberto.'),
        ('Oficina/Janela', 'Use um recipiente de vidro higienizado para fermentar kefir em temperatura ambiente.'),
        ('Parque/Pedra', 'Coe o kefir e transfira a bebida para a geladeira; refrigere logo após o preparo.'),
        ('Praia/Rosa', 'Guarde o kefir coado na geladeira e conserve o líquido refrigerado até o consumo.'),
    ), 'kefir'),
])
def test_05_topics_and_subtopics_from_unknown_prose_without_provider(case, monkeypatch, passages, anchor):
    # Test the local lexical floor independently of installed weights.
    monkeypatch.delenv('BRAIN_SCRAP_COMMUNITY_ENCODER_DIR', raising=False)
    for path, body in passages:
        note(case, f'Estudos/{path}.md', body)
    note(case, 'Estudos/Ruído.md', f'Não tratei de {anchor}; foi apenas uma menção casual durante o almoço.')
    with patch.object(type(case.service), 'fixture', staticmethod(lambda vault: False)):
        cycle = discover(case)
        with api_for(case) as client:
            assert decide(client, 'preview_discovery').status_code == 503
            book = open_book(client, anchor)
    assert cycle['processed'] == 5
    assert {Path(item['path']).stem for item in book['items']} == {Path(path).name for path, _ in passages}
    assert len(book['subtopics']) >= 2


def test_06_new_source_by_title_past_first_hundred(case):
    existing = reference(case)
    for index in range(100):
        note(case, f'Estudos/A{index:03}.md', 'Ficha sintética descreve uma gaveta de sementes.')
    note(case, 'Estudos/Zeta.md', 'Nota recém criada sobre a caixa cinza.')
    with api_for(case) as client:
        found = client.get(API + '/library/' + existing['id'] + '/sources', params={'query': 'Zeta'}).json()
        assert [entry['path'] for entry in found['sources']] == ['Estudos/Zeta.md']


def test_local_encoder_connects_paraphrases_without_a_shared_word(case):
    from brain_scrap.speciality_encoder import local_encoder
    from brain_scrap.speciality_recovery import tokens

    if local_encoder() is None:
        pytest.skip('Requer os pesos locais opcionais.')
    notes = {
        'Colina/Aro': 'Gire o aro do telescópio até a imagem da estrela ficar nítida.',
        'Vale/Partida': 'Ajuste a ocular para tirar o borrão dos astros observados.',
        'Serra/Marca': 'Alinhe a lente com o ponto luminoso antes de medir a posição no céu.',
        'Ilha/Forma': 'Sem focar o instrumento óptico, não dá para distinguir os contornos do planeta.',
    }
    assert not set.intersection(*(tokens(text) for text in notes.values()))
    for path, body in notes.items():
        note(case, f'Estudos/{path}.md', body)
    note(case, 'Estudos/Mercado.md', 'Alinhamos o preço da cebola e guardamos a nota fiscal da feira.')
    with patch.object(type(case.service), 'fixture', staticmethod(lambda vault: False)):
        assert discover(case)['processed'] == 5
        with api_for(case) as client:
            book, = client.get(API + '/library').json()['books']
            details = client.get(API + '/library/' + book['id']).json()
            assert {item['path'] for item in details['items']} == {f'Estudos/{path}.md' for path in notes}
            assert len(details['subtopics']) == 2


def test_local_encoder_separates_watering_and_drainage(case):
    from brain_scrap.speciality_encoder import local_encoder

    if local_encoder() is None:
        pytest.skip('Requer os pesos locais opcionais.')
    for path, body in SUCCULENTS:
        note(case, f'Estudos/{path}.md', body)
    discover(case)
    with api_for(case) as client:
        result = open_book(client, 'suculentas')
    grouped = {}
    for item in result['items']:
        grouped.setdefault(item['heading'], set()).add(Path(item['path']).stem)
    assert {frozenset(group) for group in grouped.values()} == {
        frozenset({'Rocha', 'Pátio'}), frozenset({'Recipiente', 'Planejamento'})
    }


def test_07_retry_requires_new_preview_and_consumes_another_attempt(case):
    seed_proposal(case)
    discover(case)
    with api_for(case) as client:
        first_id = str(uuid4())
        preview = decide(client, 'preview_discovery', identity=first_id).json()
        with patch('brain_scrap.speciality.labels_for', side_effect=ValueError('invalid fixture response')):
            assert decide(client, 'authorize_discovery', identity=first_id,
                          fingerprint=preview['fingerprint']).status_code == 409
        assert decide(client, 'authorize_discovery', identity=first_id,
                      fingerprint=preview['fingerprint']).status_code == 409
        assert decide(client, 'authorize_discovery',
                      fingerprint=preview['fingerprint']).status_code == 409
        second_id = str(uuid4())
        fresh = decide(client, 'preview_discovery', identity=second_id).json()
        success = decide(client, 'authorize_discovery', identity=second_id, fingerprint=fresh['fingerprint'])
        assert success.status_code == 200 and success.json()['evaluated'] == preview['items']
    with case.service.connection() as db:
        assert db.execute('SELECT count(*) FROM speciality_attempts WHERE vault=?', (case.key,)).fetchone()[0] == 2


def test_08_response_from_before_pause_is_discarded_after_resume(case, monkeypatch):
    monkeypatch.delenv('BRAIN_SCRAP_SPECIALITY_SIMULATE_CODEX')
    monkeypatch.setenv('BRAIN_SCRAP_SPECIALITY_AUTHORIZED_SYNTHETIC_CODEX', '1')
    seed_proposal(case)
    discover(case)

    def fake_generate(provider, *_):
        with provider.before_send():
            pass
        cycle = case.service.cycle(case.key)
        assert case.service.request_run(uuid4().hex, 'stop', target=cycle['id'])['state'] == 'paused'
        assert case.service.request_run(uuid4().hex, 'resume', target=cycle['id'])['state'] == 'queued'
        return {'classifications': [{'id': 1, 'theme': 'Papel', 'subtopic': 'Fibras'}]}

    monkeypatch.setattr(CodexAnalysis, 'generate', fake_generate)
    with api_for(case) as client:
        identity = str(uuid4())
        batch = decide(client, 'preview_discovery', identity=identity).json()
        result = decide(client, 'authorize_discovery', identity=identity, fingerprint=batch['fingerprint'])
        assert result.status_code == 409
        assert decide(client, 'preview_discovery').json()['coverage']['checked_passages'] == 0


def test_first_pause_is_visible_without_old_inventory_counters(case):
    with api_for(case) as client:
        response = client.post(API + '/runs', json={'action': 'stop', 'id': str(uuid4())})
        response.raise_for_status()
        status = client.get(API, params={'summaries': True}).json()
        assert status['cycle']['state'] == 'paused'
        assert 'scanned' not in status['cycle']
        assert 'pausada' in status['suggestion_message']


def test_popup_navigation_lands_on_static_shell_without_opening_the_data_api(case):
    with api_for(case) as client:
        navigation = {'sec-fetch-site': 'cross-site', 'sec-fetch-mode': 'navigate', 'sec-fetch-dest': 'document'}
        assert client.get('/speciality-audition#proposals', headers=navigation).status_code == 200
        assert client.get(API + '/library', headers=navigation).status_code == 403
        assert client.get('/speciality-audition', headers={**navigation, 'sec-fetch-dest': 'iframe'}).status_code == 403


def test_09_dismissed_book_keeps_grounded_context_without_a_navigation_target(case):
    seed_proposal(case, 'Papel artesanal')
    seed_proposal(case, 'Encadernação')
    note(case, 'Estudos/Papel artesanal/extra.md',
         '# Papel artesanal\n## Fibras\n- Separe o papel já seco e preserve a posição de cada folha.\n'
         '[[Estudos/Encadernação/1]]')
    discover(case)
    with api_for(case) as client:
        origin = open_book(client, 'Papel artesanal')
        target = open_book(client, 'Encadernação')
        decide(client, 'accept', target=origin['id'], fingerprint=origin['fingerprint']).raise_for_status()
        before = client.get(API + '/library/' + origin['id']).json()['connections']
        assert any(edge['id'] == target['id'] for edge in before)
        decide(client, 'dismiss', target=target['id']).raise_for_status()
        edges = client.get(API + '/library/' + origin['id']).json()['connections']
        assert not any(edge.get('id') == target['id'] for edge in edges)
        assert any(edge.get('sources') and edge['name'] == target['name'] for edge in edges)

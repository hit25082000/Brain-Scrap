"""Read-only library checks against a normal vault with an isolated application database."""
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from brain_scrap import AppSettings, JobStore, SettingsStore
from brain_scrap.curation import Note, assess, rank
from brain_scrap.formatter import render_obsidian_markdown
from brain_scrap.models import NoteDraft
from brain_scrap.speciality import SpecialityService
from brain_scrap.speciality_reference import digest, parse_source
from test_speciality_review import API, api_for


@pytest.fixture
def local(tmp_path):
    vault = tmp_path / 'vault'
    (vault / 'Domain').mkdir(parents=True)
    settings = AppSettings()
    settings.obsidian.vault_path = str(vault)
    store = SettingsStore(tmp_path / 'data')
    store.save(settings)
    jobs = JobStore(tmp_path / 'data')
    service = SpecialityService(store, jobs)
    _, key = service.vault()
    service.save_config(key, {'revision': 0, 'includes': ['Domain'], 'excludes': []})
    assert not service.fixture(vault)
    yield service
    jobs._db.close()


def add(service, path, text):
    target = service.vault()[0] / 'Domain' / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')
    return target


def scan(service):
    service.request_run(uuid4().hex, 'discover')
    assert service.tick()['state'] == 'ready'


def snapshot(service):
    return {p: p.read_bytes() for p in service.vault()[0].rglob('*.md')}


@pytest.mark.parametrize('original', [
    'Use o teste A & B por 7 dias. Não aumente o orçamento se faltar estoque.',
    'Primeira linha com <limite>.\nVerifique o valor real.\nNão use.',
    'A primeira frase tem dados. ' + 'Confira a origem da informação antes de publicar. ' * 45 + 'Exceto em 30 dias.',
])
def test_original_is_complete_and_quotable(original):
    draft = NoteDraft(title='Orçamento', category='Anúncios', raw_content=original, summary='Resumo da campanha',
                      source_metadata={'canonical_url': 'https://example.test/a', 'source_type': 'web'})
    text = render_obsidian_markdown(draft)
    source = parse_source('Orçamento.md', text, digest(text))
    quotes = [item['quote'] for item in source['items']]
    assert ' '.join(' '.join(quotes).split()) == ' '.join(original.split())
    assert all(q in original and len(q) <= 600 for q in quotes)
    assert source['reading'][0]['section'] == 'Resumo'


def test_numbers_and_negation_are_not_redundant():
    base = 'Aumente o orçamento após 7 dias de campanha com vendas confirmadas e custo por cliente verificado.'
    def note(name, text):
        return Note(Path(name), {'canonical_url': name, 'title': 'Campanha'}, '## Resumo\nCampanha', '', text)
    original = note('a', base)
    for text in (base.replace('7 dias', '30 dias'), 'Não ' + base.lower()):
        new = note('b', text)
        assert assess(new, rank(new, [original]))[1] != 'Redundante'


def test_category_uses_current_notes_and_preserves_source_links(local):
    add(local, 'Modelos/Exemplo.md', 'Sobre o modelo:\nA ideia principal está aqui.\n'
        'Quando ele ajuda:\n- Use com prazos curtos.\nQuando ele não se aplica:\n- Evite em tarefas urgentes.')
    add(local, 'Outra pasta/Nota.md', '---\ncategory: Marketing/Meta Ads\n---\nAplique a regra após 7 dias.')
    add(local, 'Outra pasta/Cópia.md', '---\ncategory: Marketing/Meta Ads\n---\nAplique a regra após 7 dias.')
    add(local, 'Outra pasta/Exceção.md', '---\ncategory: Marketing/Meta Ads\n---\nNão aplique a regra após 30 dias.')
    scan(local)
    with api_for(SimpleNamespace(service=local)) as client:
        books = client.get(API + '/library').json()['books']
        assert {b['name'] for b in books} == {'Marketing/Meta Ads', 'Modelos'}
        detail = client.get(API + '/library/' + books[0]['id']).json()
        assert detail['source_total'] == 3 and detail['total'] == 2
        assert detail['category']['repeated'] == 1
        repeated = next(item for item in detail['items'] if item['occurrences'] == 2)
        assert len(repeated['repeated_in']) == 1
        assert all(item['uri'].startswith('obsidian://open?') for item in detail['items'])
        assert {i['quote'] for i in detail['items']} == {
            'Aplique a regra após 7 dias.', 'Não aplique a regra após 30 dias.'}
        model = client.get(API + '/library/' + books[1]['id']).json()
        assert {i['heading'] for i in model['highlights']} == {'Ideia principal', 'Quando usar', 'Cuidados'}
        assert client.get(API + '/library', params={'query': 'Exceção'}).json()['total'] == 1


def test_category_synthesis_cites_all_current_sources_without_counting_itself(local):
    first = add(local, 'Design/A.md', 'Use a tabela para comparar os valores.')
    second = add(local, 'Design/B.md', 'Confira as colunas em telas estreitas.')
    vault, key = local.vault()
    page = vault / 'Especialidades/Design.md'
    page.parent.mkdir()
    page.write_text(
        '---\ntipo_de_nota: Síntese de especialidade\ncategory: Design\nespecialidade: Design\nfontes:\n'
        f'  Domain/Design/A.md: "{digest(first.read_bytes())}"\n'
        f'  Domain/Design/B.md: "{digest(second.read_bytes())}"\n'
        '---\n# Design\n## Tabelas\nCompare os valores em diferentes telas.\n'
        '[[Domain/Design/A]] · [[Domain/Design/B]]\n', encoding='utf-8')
    local.save_config(key, {**local.config(key), 'includes': ['.']})
    scan(local)
    with api_for(SimpleNamespace(service=local)) as client:
        books = client.get(API + '/library').json()['books']
        assert len(books) == 1 and books[0]['notes'] == 2
        url = API + '/library/' + books[0]['id']
        detail = client.get(url).json()
        assert detail['total'] == 2 and not detail['highlights']
        assert detail['synthesis'][0]['sources'] == ['Domain/Design/A.md', 'Domain/Design/B.md']
        second.write_text('Confira as colunas em telas grandes.', encoding='utf-8')
        assert client.get(url).json()['synthesis'] == []
        scan(local)
        assert client.get(url).json()['synthesis'] == []


def test_reorganize_and_undo_are_batch_operations_bound_to_revisions(local):
    first = add(local, 'Origem/Anúncios.md', 'Ajuste o título depois de conferir o resultado.')
    add(local, 'Origem/Campanha.md', 'Confira o anúncio antes de publicar.')
    _, key = local.vault()
    local.save_config(key, {**local.config(key), 'rules': {
        **local.config(key)['rules'], 'labels': [{'category': 'Marketing', 'terms': ['anúncios', 'campanha']}]}})
    scan(local)
    initial = local.library_state(key)['groups']
    with api_for(SimpleNamespace(service=local)) as client:
        endpoint = API + '/organization'
        preview = client.post(endpoint, json={'action': 'preview'}).json()
        assert len(preview['changes']) == 2
        first.write_text('Nova orientação para a campanha.', encoding='utf-8')
        assert client.post(endpoint, json={'action': 'apply', 'fingerprint': preview['fingerprint']}).status_code == 409
        assert local.library_state(key)['groups'] == initial
        before = snapshot(local)
        preview = client.post(endpoint, json={'action': 'preview'}).json()
        applied = client.post(endpoint, json={'action': 'apply', 'fingerprint': preview['fingerprint']}).json()
        assert applied['can_undo'] and set(local.library_state(key)['groups'].values()) == {'Marketing'}
        reopened = SpecialityService(local.settings_store, local.jobs)
        assert reopened.organize('undo', 'topic', applied['fingerprint'])['can_undo'] is False
        assert reopened.library_state(key)['groups'] == initial
        assert snapshot(local) == before


def test_review_is_approved_and_reversible_without_moving_notes(local):
    add(local, 'Estudos/A.md', 'Consulte a regra antes de publicar.')
    add(local, 'Estudos/B.md', 'Consulte a regra antes de publicar.')
    add(local, 'Estudos/Vazia.md', '')
    before = snapshot(local)
    scan(local)
    with api_for(SimpleNamespace(service=local)) as client:
        endpoint = API + '/review'
        queue = client.get(endpoint).json()
        assert [item['reason'] for item in queue['items']] == ['duplicate', 'empty']
        payload = {'action': 'remove', 'targets': [i['id'] for i in queue['items']], 'fingerprint': queue['fingerprint']}
        assert client.post(endpoint, json=payload, headers={'X-Speciality-Session': 'invalid'}).status_code == 403
        result = client.post(endpoint, json=payload).json()
        assert result['totals']['removed'] == 2
        assert result['totals']['removed_redundant'] == result['totals']['removed_redundant_passages'] == 1
        assert client.post(endpoint, json=payload).status_code == 409
        assert client.get(endpoint).json()['total'] == 0
        scan(local)
        removed = client.get(endpoint, params={'status': 'removed'}).json()
        assert removed['total'] == 2
        assert client.get(API + '/library').json()['books'][0]['notes'] == 1
        client.post(endpoint, json={**payload, 'action': 'restore', 'fingerprint': removed['fingerprint']}).raise_for_status()
        assert client.get(endpoint).json()['total'] == 2
        assert snapshot(local) == before


def test_user_can_set_review_window_and_skip_empty_notes(local):
    add(local, 'Estudos/Vazia.md', '')
    with api_for(SimpleNamespace(service=local)) as client:
        data = client.get(API).json()
        config = data['settings']
        config.update(enabled=True, frequency='weekly', weekday=3, review_time='14:15')
        config['rules']['empty'] = False
        client.put(API + '/settings', json=config).raise_for_status()
        assert local.tick(datetime(2026, 12, 24, 14, 14)) is None
        assert local.tick(datetime(2026, 12, 24, 14, 15))['state'] == 'ready'
        assert client.get(API + '/review').json()['total'] == 0
        assert client.put(API + '/settings', json={**config, 'review_time': '24:00'}).status_code == 422


def test_approved_removal_expires_when_evidence_changes_or_leaves_scope(local):
    add(local, 'A/Original.md', 'Verifique a ordem de leitura antes do lançamento.')
    copy = add(local, 'B/Cópia.md', 'Verifique a ordem de leitura antes do lançamento.')
    scan(local)
    with api_for(SimpleNamespace(service=local)) as client:
        queue = client.get(API + '/review').json()
        item, = queue['items']
        payload = {'action': 'remove', 'targets': [item['id']], 'fingerprint': queue['fingerprint']}
        client.post(API + '/review', json=payload).raise_for_status()
        assert client.get(API + '/review', params={'status': 'removed'}).json()['total'] == 1
        copy.write_text('Verifique a ordem de leitura exceto quando o teste é parcial.', encoding='utf-8')
        scan(local)
        assert client.get(API + '/review', params={'status': 'removed'}).json()['total'] == 0
        assert client.get(API + '/library').json()['total'] == 2
        config = client.get(API).json()['settings']
        client.put(API + '/settings', json={**config, 'excludes': ['Domain/B']}).raise_for_status()
        assert client.get(API + '/source', params={'path': item['path'], 'revision': item['revision']}).status_code == 404
        assert client.get(API + '/library').json()['total'] == 1


def test_manual_analysis_does_not_skip_the_next_scheduled_window(local):
    _, key = local.vault()
    config = local.config(key)
    local.save_config(key, {**config, 'enabled': True, 'frequency': 'daily', 'review_time': '13:30'})
    early = datetime(2026, 12, 26, 9)
    local.request_run(uuid4().hex, 'run', early)
    assert local.tick(early)['scanned'] == 0
    add(local, 'Conteúdo.md', 'Revise os dados usados na comparação.')
    assert local.tick(early.replace(hour=13, minute=29))['scanned'] == 0
    assert local.tick(early.replace(hour=13, minute=30))['scanned'] == 1
    assert local.tick(early.replace(hour=13, minute=31))['scanned'] == 1


def test_generic_words_and_links_are_not_specialties(local):
    for index, subject in enumerate(['madeira', 'cinema', 'receitas', 'café']):
        add(local, f'Assunto {index}.md', f'Sobre como criar muito conteúdo em {subject} https://example.test/{subject}')
    scan(local)
    with api_for(SimpleNamespace(service=local)) as client:
        books = client.get(API + '/library').json()['books']
        assert [(book['name'], book['state']) for book in books] == [('Sem categoria', 'category')]

import pytest

from brain_scrap.speciality_reference import inventory, reference_items, publish, read_latest


def test_literal_sources_and_overflow(tmp_path):
    folder = tmp_path / 'Estudos'
    folder.mkdir()
    note = folder / 'Teclado.md'
    note.write_text('# Acessibilidade\n' + '\n'.join(
        f'- Pressione Tab no controle {i} e valide o foco visível.' for i in range(13)
    ), encoding='utf-8')
    sources, issues = inventory(tmp_path, ['Estudos'], [])
    items = reference_items(sources, 'Acessibilidade', ['teclado'], [])
    assert not issues
    assert len(items) == 13
    for item in items:
        assert item['path'] == 'Estudos/Teclado.md'
        assert item['section'] == 'Acessibilidade'
        assert note.read_text(encoding='utf-8').splitlines()[item['line'] - 1].endswith(item['quote'])
    assert len({item['id'] for item in items}) == 13


def test_publication_preserves_manual_text_and_rejects_partial_generation(tmp_path):
    topic = {'id': 'abc', 'name': 'Acessibilidade', 'parent': None}
    first = publish(tmp_path, topic, {'items': []})
    canonical = tmp_path / 'Speciality Audition' / 'Acessibilidade.md'
    with canonical.open('a', encoding='utf-8') as stream:
        stream.write('\nReflexão pessoal.\n')
    before = canonical.read_bytes()
    second = publish(tmp_path, topic, {'items': [{'id': 'new', 'text': 'Passe com Tab.'}]})
    assert canonical.read_bytes() == before
    assert first['id'] != second['id']
    assert read_latest(tmp_path, 'abc')['revision']['id'] == second['id']
    (tmp_path / second['path']).unlink()
    status = read_latest(tmp_path, 'abc')
    assert status['revision']['id'] == first['id']
    assert status['state'] == 'pending'


def test_symlinks_and_derivatives_are_not_sources(tmp_path):
    (tmp_path / 'normal.md').write_text('# Tema\nFaça a inspeção antes de publicar.', encoding='utf-8')
    (tmp_path / 'movida.md').write_text(
        '---\nbrain_scrap: speciality-audition\n---\nTrecho privado.', encoding='utf-8'
    )
    sources, _ = inventory(tmp_path, ['.'], [])
    assert list(sources) == ['normal.md']


def test_quick_chat_excludes_derivatives_from_sync_and_direct_read(tmp_path):
    from brain_scrap.obsidian_rag import ObsidianVaultRAG

    folder = tmp_path / 'Speciality Audition'
    folder.mkdir()
    (folder / 'Privada.md').write_text('# Nunca indexar\nTrecho secreto fictício.', encoding='utf-8')
    (tmp_path / 'Derivada movida.md').write_text(
        '---\nbrain_scrap: speciality-audition\n---\nTexto não elegível.', encoding='utf-8')
    (tmp_path / 'Controle.md').write_text(
        '# Controle\nUm texto normal que está disponível. ![[Speciality Audition/Privada]]',
        encoding='utf-8')
    calls = []

    def spy(texts):
        calls.extend(texts)
        return [[1.0, 0.0] for _ in texts]

    with ObsidianVaultRAG(tmp_path, db_path=tmp_path / 'test.db', embed_fn=spy) as rag:
        rag.sync_index(embed=True)
        assert calls and all('secreto' not in text and 'Privada' not in text for text in calls)
        with pytest.raises(FileNotFoundError):
            rag.read_note('Speciality Audition/Privada')
        with pytest.raises(FileNotFoundError):
            rag.read_note('Derivada movida')
        assert 'normal' in rag.read_note('Controle').content


def test_schedule_catches_up_on_reopen_and_publishes_without_editing_note(tmp_path, monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace
    from brain_scrap.db import JobStore
    from brain_scrap.speciality import SpecialityService, week_start

    vault = tmp_path / 'vault'
    vault.mkdir()
    (vault / '.brain-scrap-fixture').touch()
    monkeypatch.setenv('BRAIN_SCRAP_SPECIALITY_TEST_ROOT', str(tmp_path))
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_DIR', str(tmp_path / 'data'))
    store = SimpleNamespace(load=lambda: SimpleNamespace(obsidian=SimpleNamespace(vault_path=str(vault))))
    service = SpecialityService(store, JobStore(tmp_path / 'data'))
    _, key = service.vault()
    service.save_config(key, {'revision': 0, 'enabled': True, 'includes': ['.'], 'excludes': []})
    source = vault / 'Teclado.md'
    source.write_text('# Acessibilidade\n- Pressione Tab antes de publicar.\n', encoding='utf-8')
    service.create_topic(vault, key, 'teclado', 'Acessibilidade', 'Testar teclado', ['tab'], [])
    assert service.tick(datetime(2026, 12, 7, 8, 59)) is None
    service.tick(datetime(2026, 12, 7, 9))
    source.write_text('# Acessibilidade\n- Confira a ordem de foco antes de publicar.\n', encoding='utf-8')
    result = service.tick(datetime(2026, 12, 23, 12))
    assert result['week'] == '2026-12-21'
    assert result['covered_weeks'] == ['2026-12-14', '2026-12-21']
    assert result['processed'] == 1
    assert result['state'] == 'ready'
    assert 'ordem de foco' in read_latest(vault, 'teclado')['revision']['content']['items'][0]['quote']
    assert service.tick(datetime(2026, 12, 23, 13))['id'] == result['id']
    assert week_start(datetime(2026, 12, 14, 8, 59)).isoformat() == '2026-12-07'


def test_discovery_and_division_depend_on_distinct_sources(tmp_path):
    from brain_scrap.speciality_proposals import topic_proposals

    for index in range(4):
        note = tmp_path / f'estudo-{index}.md'
        body = ['# Front-end', '## Acessibilidade']
        body.extend(f'- Confira a leitura do controle {index}-{value} com Tab.' for value in range(2))
        body.append('## Performance')
        body.extend(f'- Meça o carregamento da página {index}-{value} com cache vazio.' for value in range(2))
        note.write_text('\n'.join(body), encoding='utf-8')
    sources, _ = inventory(tmp_path, ['.'], [])
    proposals = topic_proposals(sources, [])
    assert [(proposal['name'], proposal['sources']) for proposal in proposals] == [('Front-end', 4)]
    topic = {'id': 'front', 'name': 'Front-end', 'terms': ['tab', 'cache'], 'pinned': [], 'parent': None}
    division, = topic_proposals(sources, [topic])
    assert division['kind'] == 'split'
    assert {part['heading'] for part in division['groups']} == {'Acessibilidade', 'Performance'}
    assert sum(len(part['items']) for part in division['groups']) == 16


def test_new_backlink_between_prepare_and_move_blocks_completion(tmp_path):
    from brain_scrap.speciality_cleanup import assess_move

    (tmp_path / 'Estudos').mkdir()
    (tmp_path / 'Arquivo da curadoria').mkdir()
    a = tmp_path / 'Estudos/A.md'
    a.write_text('# A\n- Confira a lista antes da entrega.', encoding='utf-8')
    path = 'Estudos/A.md'
    archive = 'Arquivo da curadoria/Estudos/A.md'
    sources, _ = inventory(tmp_path, ['Estudos'], [])
    evidence = assess_move(tmp_path, path, archive, sources[path]['revision'], 'prepare')
    assert not evidence['issues']
    (tmp_path / 'Outro.md').write_text('[[Estudos/A]]', encoding='utf-8')
    (tmp_path / archive).parent.mkdir()
    a.rename(tmp_path / archive)
    after = assess_move(tmp_path, path, archive, sources[path]['revision'], 'verify', evidence['outgoing'])
    assert any('Outro.md' in item for item in after['issues'])


def test_subscription_preemption_and_durable_attempt_limit(tmp_path):
    from brain_scrap.db import JobStore
    from brain_scrap.speciality_dispatch import SubscriptionArbiter, DispatchError

    jobs = JobStore(tmp_path)
    arbiter = SubscriptionArbiter(jobs.path)

    def delayed(cancelled):
        jobs.enqueue_analysis('thought', 'vault', 'thought.md')
        assert cancelled()
        return 'resultado tardio'

    with pytest.raises(DispatchError, match='prioridade'):
        arbiter.speciality('vault', '2026-week', 'a', delayed)
    with arbiter.thought():
        jobs.set_analysis_status('thought', 'completed')
    for index in range(4):
        instance = SubscriptionArbiter(jobs.path)
        assert instance.speciality('vault', '2026-week', f'ok-{index}', lambda _: index) == index
    with pytest.raises(DispatchError, match='Cinco'):
        arbiter.speciality('vault', '2026-week', 'sixth', lambda _: None)


def test_index_purges_legacy_embedding_after_a_note_is_marked(tmp_path):
    from brain_scrap.obsidian_rag import ObsidianVaultRAG

    old = tmp_path / 'Legado.md'
    old.write_text('---\naliases: [Antigo]\n---\n# Marcador\nEvidência privada de teste.', encoding='utf-8')
    (tmp_path / 'Controle.md').write_text('# Controle\nMaterial normal. [[Antigo]]', encoding='utf-8')
    received = []

    def spy(texts):
        received.extend(texts)
        return [[1.0, 0.0] for _ in texts]

    with ObsidianVaultRAG(tmp_path, db_path=tmp_path / 'legacy.db', embed_fn=spy) as rag:
        rag.sync_index(embed=True)
        assert any('privada' in text for text in received)
        old.write_text('---\nbrain_scrap: speciality-audition\n---\nEvidência privada de teste.', encoding='utf-8')
        with rag._conn:
            rag._conn.execute("DELETE FROM meta WHERE key='speciality_privacy_version'")
        received.clear()
        with pytest.raises(FileNotFoundError):
            rag.read_note('Antigo')
        rag.sync_index(embed=True)
        assert not any('privada' in text for text in received)
        with rag._conn:
            for table in ('files', 'chunks', 'chunks_fts'):
                assert rag._conn.execute(f'SELECT COUNT(*) FROM {table} WHERE path=?', ('Legado.md',)).fetchone()[0] == 0


def test_retry_of_identical_publication_repairs_missing_receipt(tmp_path):
    from brain_scrap.speciality_reference import publish

    topic = {'id': 'retry', 'name': 'Recuperação'}
    content = {'items': []}
    first = publish(tmp_path, topic, content)
    receipt = (tmp_path / first['path']).with_name(first['id'] + '.commit.md')
    receipt.unlink()
    recovered = publish(tmp_path, topic, content)
    assert receipt.exists()
    assert recovered['id'] == first['id']

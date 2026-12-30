from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from uuid import uuid4

import pytest

from brain_scrap import AppSettings, CapturePipeline, JobStore, SecretStore
from brain_scrap.formatter import DeterministicFormatter
from brain_scrap.models import ScrapedSource, SourceType
from brain_scrap.storage.curated import apply_batch
from brain_scrap.storage.obsidian import _vault_lock


def build(tmp_path, monkeypatch, note='Comentário P&D [2026]'):
    vault = tmp_path / 'vault'; (vault / 'Temas').mkdir(parents=True)
    (vault / 'Temas' / 'P&D [2026].md').write_text('---\naliases: [Apelido raro]\n---\nTema', encoding='utf-8')
    (vault / 'Temas' / 'Outro.md').write_text('Outro tema', encoding='utf-8')
    settings = AppSettings(); settings.obsidian.vault_path = str(vault)
    jobs = JobStore(tmp_path / 'db'); url = 'https://example.org/origem'
    source = ScrapedSource(url=url, canonical_url=url, source_type=SourceType.web, title='Fonte P&D', text='Texto original da fonte para curadoria.')
    pipe = CapturePipeline(settings, SecretStore(tmp_path / 'secrets'), jobs, scraper_router=SimpleNamespace(scrape=lambda _: source), formatter=DeterministicFormatter())
    monkeypatch.setattr(pipe, '_format_user_note', lambda n, _: n)
    job = pipe.capture_url(url)
    assert job.status == 'completed', job.error
    pipe.add_note_to_job(job.id, note, str(uuid4()))
    old = Path(job.saved_path); new = old.parent / 'Outro' / 'Fonte [nova].md'
    text = old.read_text(encoding='utf-8')
    text = text.replace('<!-- brain-scrap:links:end -->', '<!-- brain-scrap:links:end -->\n[link livre](../../Temas/Outro.md)\n\nTexto livre [referência](../../Temas/P%26D%20%5B2026%5D.md)')
    old.write_text(text, encoding='utf-8')
    thought = next((vault / 'thoughts').glob('*.md'))
    original_ref = old.relative_to(vault).with_suffix('').as_posix()
    thought_text = thought.read_text(encoding='utf-8').replace('<!-- brain-scrap:links:end -->', '[[' + original_ref + ']]\n<!-- brain-scrap:links:end -->')
    thought.write_text(thought_text, encoding='utf-8')
    with thought.open('a', encoding='utf-8') as f: f.write('\nTexto livre [[' + original_ref + ']]\n')
    with thought.open('ab') as f: f.write(b'\nLinha LF\r\nFim misto\n')
    return vault, settings, jobs, pipe, job, old, new, thought


@pytest.mark.parametrize('legacy', [False, True])
def test_move_retargets_managed_links_and_rolls_back(tmp_path, monkeypatch, legacy):
    vault, settings, jobs, pipe, job, old, new, thought = build(tmp_path, monkeypatch)
    if legacy:
        text = old.read_text(encoding='utf-8').replace('<!-- brain-scrap:links:start -->\n', '').replace('<!-- brain-scrap:links:end -->\n', '')
        old.write_text(text, encoding='utf-8')
    try:
        from brain_scrap.models import CaptureJob, JobStatus
        pending = CaptureJob(url=job.url, status=JobStatus.failed, saved_path=str(old), storage_id='obsidian')
        jobs.create_job(pending)
        jobs.reserve_scrap_note(str(uuid4()), pending.id, str(vault.resolve()), 'Anotação pendente')
        original = old.read_bytes(); thought_before = thought.read_bytes()
        index_before = (vault / '.brain-scrap-index.json').read_bytes()
        content = original.decode('utf-8-sig').replace('\r\n', '\n')
        backup = vault / 'rollback.zip'
        real_sync = jobs.sync_notes
        def fail_after_sync(updates):
            real_sync(updates)
            raise OSError('falha simulada')
        monkeypatch.setattr(jobs, 'sync_notes', fail_after_sync)
        with _vault_lock(vault), pytest.raises(OSError):
            apply_batch(settings.obsidian, jobs, [(old, new, original, content)], backup)
        assert old.read_bytes() == original and thought.read_bytes() == thought_before and not new.exists()
        assert (vault / '.brain-scrap-index.json').read_bytes() == index_before
        assert jobs.get_job(job.id).saved_path == str(old)
        assert jobs.get_job(pending.id).saved_path == str(old)
        from zipfile import ZipFile
        with ZipFile(backup) as archive:
            assert archive.read(thought.relative_to(vault).as_posix()) == thought_before
            assert archive.read(old.relative_to(vault).as_posix()) == original
        monkeypatch.setattr(jobs, 'sync_notes', real_sync)
        with _vault_lock(vault):
            apply_batch(settings.obsidian, jobs, [(old, new, original, content)], vault / 'ok.zip')
        assert not old.exists() and new.is_file()
        assert jobs.get_job(job.id).saved_path == str(new)
        assert jobs.get_job(pending.id).saved_path == str(new)
        body = thought.read_text(encoding='utf-8')
        assert 'Texto livre [[' + old.relative_to(vault).with_suffix('').as_posix() + ']]' in body
        assert body.count(quote('Fonte [nova].md', safe='')) == 2
        assert thought.read_bytes().endswith(b'\nLinha LF\r\nFim misto\n')
        moved = new.read_text(encoding='utf-8')
        assert 'Comentário P&D [2026]' in moved and 'Texto original da fonte' in moved
        assert 'Texto livre [referência](../../Temas/P%26D%20%5B2026%5D.md)' in moved
        assert '[link livre](../../Temas/Outro.md)' in moved
        assert quote('P&D [2026].md', safe='') in moved
        assert '../../../Temas/' in moved
    finally:
        pipe.shutdown()


def test_thought_never_matches_url_scan_or_index(tmp_path):
    import hashlib, json
    from brain_scrap.config import ObsidianSettings
    from brain_scrap.models import NoteDraft
    from brain_scrap.storage.obsidian import ObsidianVaultStorage
    vault = tmp_path / 'vault'; thoughts = vault / 'thoughts'; thoughts.mkdir(parents=True)
    url = 'https://example.org/shared'
    thought = thoughts / 'pensamento.md'
    thought.write_text('---\nbrain_scrap: thought\n---\n' + url, encoding='utf-8')
    key = hashlib.sha256(('url:' + url).encode()).hexdigest()
    (vault / '.brain-scrap-index.json').write_text(json.dumps({key:'thoughts/pensamento.md'}), encoding='utf-8')
    settings = ObsidianSettings(vault_path=str(vault), target_folder='thoughts', auto_organize_categories=False)
    store = ObsidianVaultStorage(settings)
    receipt = store.save_note(NoteDraft(title='Outro', source_metadata={'url': url}), 'Novo scrap', url)
    assert receipt.duplicate_action == 'created' and Path(receipt.path_or_uri) != thought
    assert thought.read_text(encoding='utf-8').endswith(url)


def test_recovery_by_capture_identity_with_rename_policy(tmp_path, monkeypatch):
    from brain_scrap.models import DuplicatePolicy, JobStatus
    vault = tmp_path / 'vault'; vault.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.obsidian.duplicate_policy = DuplicatePolicy.rename
    jobs = JobStore(tmp_path / 'db'); url = 'https://example.org/identidade'
    source = ScrapedSource(url=url, canonical_url=url, source_type=SourceType.web, title='Fonte', text='Conteúdo sintético')
    pipe = CapturePipeline(settings, SecretStore(tmp_path / 'secrets'), jobs, scraper_router=SimpleNamespace(scrape=lambda _: source), formatter=DeterministicFormatter())
    monkeypatch.setattr(pipe, '_format_user_note', lambda n, _: n)
    save = pipe._save_note
    def interrupted(*args):
        save(*args)
        raise OSError('falha antes do recibo')
    monkeypatch.setattr(pipe, '_save_note', interrupted)
    job = pipe.capture_url(url, note='Nota pendente')
    assert job.status == JobStatus.failed and not job.saved_path
    pipe.recover_pending_notes(job.id)
    recovered = jobs.get_job(job.id)
    assert recovered.status == JobStatus.completed and Path(recovered.saved_path).is_file()
    assert not jobs.pending_scrap_notes(job.id)
    assert len(list((vault / 'thoughts').glob('*.md'))) == 1
    pipe.shutdown()


def test_pending_recovery_ignores_thought_with_same_url(tmp_path):
    from brain_scrap.models import CaptureJob, JobStatus
    vault = tmp_path / 'vault'; root = vault / 'Domain'; root.mkdir(parents=True)
    url = 'https://example.org/shared'
    (root / 'pessoal.md').write_text('---\nbrain_scrap: thought\nsource_type: web\ncanonical_url: ' + url + '\n---\nTexto', encoding='utf-8')
    settings = AppSettings(); settings.obsidian.vault_path = str(vault)
    jobs = JobStore(tmp_path / 'db'); job = CaptureJob(url=url, status=JobStatus.failed)
    jobs.create_job(job); jobs.reserve_scrap_note(str(uuid4()), job.id, str(vault.resolve()), 'Preservada')
    pipe = CapturePipeline(settings, SecretStore(tmp_path / 'secrets'), jobs)
    pipe.recover_pending_notes(job.id)
    assert jobs.get_job(job.id).saved_path is None and jobs.pending_scrap_notes(job.id)
    pipe.shutdown()


def test_job_lookup_rejects_thought_receipt(tmp_path):
    from brain_scrap.models import CaptureJob, JobStatus
    vault = tmp_path / 'vault'; vault.mkdir()
    thought = vault / 't.md'; thought.write_text('---\nbrain_scrap: thought\n---\nhttps://example.org/shared', encoding='utf-8')
    jobs = JobStore(tmp_path / 'db')
    job = CaptureJob(url='https://example.org/shared', status=JobStatus.completed, saved_path=str(thought), storage_id='obsidian')
    jobs.create_job(job)
    assert jobs.find_completed_duplicate(job.url) is None
    assert jobs.find_completed_by_url(job.url) is None


def test_rollback_if_write_raises_after_replacing_thought(tmp_path, monkeypatch):
    from brain_scrap.storage import curated
    vault, settings, jobs, pipe, job, old, new, thought = build(tmp_path, monkeypatch)
    original = old.read_bytes(); before = thought.read_bytes()
    real = curated._atomic_write
    def fail_after_write(path, data):
        real(path, data)
        if path == thought:
            monkeypatch.setattr(curated, '_atomic_write', real)
            raise OSError('interrupção depois da troca')
    monkeypatch.setattr(curated, '_atomic_write', fail_after_write)
    try:
        with _vault_lock(vault), pytest.raises(OSError):
            apply_batch(settings.obsidian, jobs, [(old, new, original, original.decode('utf-8-sig').replace('\r\n', '\n'))], vault / 'write-failure.zip')
        assert old.read_bytes() == original and thought.read_bytes() == before and not new.exists()
        assert jobs.get_job(job.id).saved_path == str(old)
    finally:
        pipe.shutdown()


def test_incomplete_managed_block_refuses_move_without_touching_files(tmp_path, monkeypatch):
    vault, settings, jobs, pipe, job, old, new, thought = build(tmp_path, monkeypatch)
    content = old.read_text(encoding='utf-8').replace('<!-- brain-scrap:links:end -->', '')
    old.write_text(content, encoding='utf-8')
    before, thought_before = old.read_bytes(), thought.read_bytes()
    try:
        with _vault_lock(vault), pytest.raises(ValueError, match='incompleto'):
            apply_batch(settings.obsidian, jobs, [(old, new, before, content)], vault / 'incomplete.zip')
        assert old.read_bytes() == before and thought.read_bytes() == thought_before and not new.exists()
        assert jobs.get_job(job.id).saved_path == str(old)
    finally:
        pipe.shutdown()


def test_unrelated_incomplete_thought_does_not_block_move(tmp_path, monkeypatch):
    vault, settings, jobs, pipe, job, old, new, thought = build(tmp_path, monkeypatch)
    unrelated = vault / 'thoughts' / 'unrelated.md'
    unrelated.write_text('---\nbrain_scrap: thought\nsubmission_id: abc\n---\n<!-- brain-scrap:links:start -->\nSem vínculo com o scrap.', encoding='utf-8')
    before_unrelated = unrelated.read_bytes(); original = old.read_bytes()
    try:
        with _vault_lock(vault):
            apply_batch(settings.obsidian, jobs, [(old, new, original, original.decode('utf-8-sig').replace('\r\n','\n'))], vault / 'unrelated.zip')
        assert new.is_file() and unrelated.read_bytes() == before_unrelated
    finally:
        pipe.shutdown()


def test_legacy_links_survive_alias_changes(tmp_path, monkeypatch):
    vault, settings, jobs, pipe, job, old, new, thought = build(tmp_path, monkeypatch, note='Apelido raro')
    (vault / 'Temas' / 'P&D [2026].md').write_text('Tema sem alias', encoding='utf-8')
    content = old.read_text(encoding='utf-8').replace('<!-- brain-scrap:links:start -->\n', '').replace('<!-- brain-scrap:links:end -->\n', '')
    old.write_text(content, encoding='utf-8'); original = old.read_bytes()
    try:
        with _vault_lock(vault):
            apply_batch(settings.obsidian, jobs, [(old, new, original, content)], vault / 'alias.zip')
        assert '../../../Temas/P%26D%20%5B2026%5D.md' in new.read_text(encoding='utf-8')
    finally:
        pipe.shutdown()

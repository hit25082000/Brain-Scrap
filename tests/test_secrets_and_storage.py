import pytest
from brain_scrap.config import ObsidianSettings, AppSettings
from brain_scrap.models import NoteDraft
from brain_scrap.secrets import SecretStore
from brain_scrap.storage import build_storage_registry
from brain_scrap.storage.obsidian import ObsidianVaultStorage
from brain_scrap.storage.webhook import JsonFolderBrainStorage, WebhookBrainStorage


def test_secrets_dpapi_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_APIFY_TOKEN', 'env-test-value')
    store = SecretStore(tmp_path)
    assert store.get_secret('APIFY_TOKEN') == 'env-test-value'
    store.set_secret('APIFY_TOKEN', 'stored-test-value')
    assert store.get_secret('APIFY_TOKEN') == 'stored-test-value'
    assert b'stored-test-value' not in (tmp_path / 'secrets.dpapi.json').read_bytes()
    assert store.get_secret_status()['APIFY_TOKEN'] == {'configured': True, 'source': 'dpapi'}
    assert 'stored-test-value' not in str(store.get_secret_status())
    store.delete_secret('APIFY_TOKEN')
    assert store.get_secret('APIFY_TOKEN') == 'env-test-value'


def test_obsidian_idempotency_and_collision(tmp_path):
    storage = ObsidianVaultStorage(ObsidianSettings(vault_path=str(tmp_path), auto_organize_categories=False, duplicate_policy="rename"))
    draft = NoteDraft(title='A:B', source_metadata={'url': 'https://example.test/a'})
    first = storage.save_note(draft, 'one', 'key1')
    again = storage.save_note(NoteDraft(title='Changed', source_metadata={'url': 'https://example.test/a'}), 'two', 'key2')
    assert first.path_or_uri == again.path_or_uri
    assert again.duplicate_action == 'skipped'
    assert (tmp_path / 'Domain' / 'A_B.md').read_text(encoding='utf-8') == 'one'
    assert storage.save_note(NoteDraft(title='A:B'), 'three', 'key3').duplicate_action == 'renamed'
    assert first.deep_link.startswith('obsidian://open?')


def test_folder_layout_and_traversal(tmp_path):
    storage = ObsidianVaultStorage(ObsidianSettings(vault_path=str(tmp_path), note_layout='folder', auto_organize_categories=False))
    receipt = storage.save_note(NoteDraft(title='CON'), 'x', 'a')
    assert (tmp_path / 'Domain' / '_CON' / '_CON.md').is_file()
    assert receipt.note_id == 'Domain/_CON/_CON'
    with pytest.raises(ValueError):
        ObsidianVaultStorage(ObsidianSettings(vault_path=str(tmp_path), target_folder='../outside')).save_note(NoteDraft(title='x'), 'x', 'b')


@pytest.mark.parametrize('policy,expected,content', [('skip', 'skipped', 'first'), ('overwrite', 'overwritten', 'second')])
def test_collision_policies(tmp_path, policy, expected, content):
    s = ObsidianVaultStorage(ObsidianSettings(vault_path=str(tmp_path), duplicate_policy=policy, auto_organize_categories=False))
    s.save_note(NoteDraft(title='test'), 'first', 'one')
    assert s.save_note(NoteDraft(title='test'), 'second', 'two').duplicate_action == expected
    assert (tmp_path / 'Domain' / 'test.md').read_text(encoding='utf-8') == content


def test_skip_policy_finds_existing_url_without_index(tmp_path):
    storage = ObsidianVaultStorage(ObsidianSettings(vault_path=str(tmp_path), auto_organize_categories=False, duplicate_policy='skip'))
    first = storage.save_note(NoteDraft(title='Original', source_metadata={'canonical_url': 'https://example.test/page?utm_source=old'}), 'Source: <https://example.test/page?utm_source=old>', 'old-key')
    (tmp_path / '.brain-scrap-index.json').unlink()
    second = storage.save_note(NoteDraft(title='Renamed title', source_metadata={'url': 'https://example.test/page'}), 'two', 'new-key')
    assert second.duplicate_action == 'skipped'
    assert second.path_or_uri == first.path_or_uri
    assert len(list((tmp_path / 'Domain').glob('*.md'))) == 1


def test_secondary_adapters_and_registry(tmp_path, monkeypatch):
    folder = JsonFolderBrainStorage(tmp_path / 'json')
    receipt = folder.save_note(NoteDraft(title='test'), 'body', 'key')
    assert folder.save_note(NoteDraft(title='new'), 'other', 'key').path_or_uri == receipt.path_or_uri
    calls = []
    class Response:
        def raise_for_status(self): pass
    monkeypatch.setattr('brain_scrap.storage.webhook.httpx.post', lambda *a, **kw: calls.append(kw) or Response())
    webhook = WebhookBrainStorage('https://example.test/hook', 'fake-token')
    assert webhook.save_note(NoteDraft(title='test'), 'body', 'key').storage_id == 'webhook'
    assert calls[0]['headers']['Idempotency-Key'] == 'key'
    assert build_storage_registry(AppSettings()).get('obsidian').storage_id == 'obsidian'


def test_concurrent_idempotent_saves(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    storage = ObsidianVaultStorage(ObsidianSettings(vault_path=str(tmp_path), auto_organize_categories=False))
    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(lambda _: storage.save_note(NoteDraft(title='Shared'), 'body', 'same-key'), range(16)))
    assert len({r.path_or_uri for r in receipts}) == 1
    assert len(list((tmp_path / 'Domain').glob('*.md'))) == 1


def test_google_key_environment_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv('BRAIN_SCRAP_COMMUNITY_GEMINI_API_KEY', raising=False)
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_GOOGLE_API_KEY', 'fake-google')
    store = SecretStore(tmp_path)
    assert store.get_secret('GEMINI_API_KEY') == 'fake-google'
    assert store.get_secret_status()['GEMINI_API_KEY'] == {'configured': True, 'source': 'env'}
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_GEMINI_API_KEY', 'fake-gemini')
    assert store.get_secret('GEMINI_API_KEY') == 'fake-gemini'

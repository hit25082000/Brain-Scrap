import json
import sqlite3

import httpx
import yaml

from brain_scrap import AppSettings, CapturePipeline, JobStore, SecretStore
from brain_scrap.config import ObsidianSettings
from brain_scrap.formatter.base import render_obsidian_markdown
from brain_scrap.formatter.llm_providers import LLMNoteFormatter
from brain_scrap.models import NoteDraft, ScrapedSource, SourceType
from brain_scrap.storage.obsidian import ObsidianVaultStorage


def test_job_store_migrates_existing_jobs_table(tmp_path):
    path = tmp_path / 'brain_scrap.db'
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE jobs (id TEXT PRIMARY KEY, url TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL)')
    payload = {'id': 'old-job', 'url': 'https://example.test', 'status': 'completed', 'created_at': '2026-01-01T00:00:00+00:00'}
    db.execute('INSERT INTO jobs VALUES (?, ?, ?, ?, ?)', ('old-job', payload['url'], payload['status'], payload['created_at'], json.dumps(payload)))
    db.commit()
    db.close()

    store = JobStore(tmp_path)
    columns = {row[1]: row for row in store._db.execute('PRAGMA table_info(jobs)')}
    assert columns['category'][3] == 1
    assert columns['category'][4] == "''"
    old = store.get_job('old-job')
    assert old is not None and old.category == '' and old.url == payload['url']


def test_obsidian_categories_scan_save_sanitize_and_link(tmp_path):
    vault = tmp_path / 'vault'
    root = vault / 'Domain'
    (root / 'AI' / 'Agents').mkdir(parents=True)
    (root / 'Modelos Mentais').mkdir()
    (root / '.hidden' / 'Ignore').mkdir(parents=True)
    (root / 'AI' / 'Agents' / 'note.md').write_text('private note', encoding='utf-8')
    storage = ObsidianVaultStorage(ObsidianSettings(vault_path=str(vault)))

    assert storage.list_existing_categories() == ['AI', 'AI/Agents', 'Modelos Mentais']
    existing = storage.save_note(NoteDraft(title='Agent patterns', category='AI/Agents'), 'existing', 'a')
    new = storage.save_note(NoteDraft(title='New idea', category='Research/Methods'), 'new', 'b')
    unsafe = storage.save_note(NoteDraft(title='Safe', category='../../CON/<bad>:name'), 'safe', 'c')

    assert existing.note_id == 'Domain/AI/Agents/Agent patterns'
    assert new.note_id == 'Domain/Research/Methods/New idea'
    assert unsafe.note_id == 'Domain/_CON/_bad__name/Safe'
    assert new.deep_link == 'obsidian://open?vault=vault&file=Domain%2FResearch%2FMethods%2FNew%20idea'
    assert (root / 'AI' / 'Agents' / 'note.md').read_text(encoding='utf-8') == 'private note'


def test_obsidian_category_depth_and_flat_mode(tmp_path):
    storage = ObsidianVaultStorage(ObsidianSettings(vault_path=str(tmp_path), category_max_depth=1))
    receipt = storage.save_note(NoteDraft(title='Bounded', category='One/Two/Three'), 'body', 'key')
    assert receipt.note_id == 'Domain/One/Bounded'
    assert storage.list_existing_categories() == ['One']


def test_llm_category_reuse_and_frontmatter():
    data = {'title': 'Agents', 'category': 'AI/Agents', 'summary': 'S', 'key_insights': [], 'detailed_notes_markdown': 'N', 'actionable_takeaways': [], 'notable_quotes': [], 'tags': [], 'related_concepts': []}
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert 'AI/Agents' in body['messages'][0]['content']
        assert 'existing_categories' in body['messages'][0]['content']
        assert 'category' in body['response_format']['json_schema']['schema']['properties']
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(data)}}]})

    formatter = LLMNoteFormatter('openai', 'test-model', client=httpx.Client(transport=httpx.MockTransport(handler)))
    source = ScrapedSource(url='https://example.test', canonical_url='https://example.test', source_type=SourceType.web, title='Agents', text='content')
    draft = formatter.format(source, existing_categories=['AI/Agents', 'Modelos Mentais'])
    assert draft.category == 'AI/Agents'
    frontmatter = yaml.safe_load(render_obsidian_markdown(draft).split('\n---\n', 1)[0][4:])
    assert frontmatter['category'] == 'AI/Agents'


def test_llm_new_category_and_disallowed_fallback():
    data = {'title': 'Agents', 'category': 'AI/Agents', 'summary': 'S', 'key_insights': [], 'detailed_notes_markdown': 'N', 'actionable_takeaways': [], 'notable_quotes': [], 'tags': [], 'related_concepts': []}
    def formatter(allow):
        response = httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(data)}}]})
        client = httpx.Client(transport=httpx.MockTransport(lambda request: response))
        return LLMNoteFormatter('openai', 'model', client=client, allow_new_categories=allow, default_category='General')
    source = ScrapedSource(url='https://example.test', canonical_url='https://example.test', source_type=SourceType.web, title='Agents', text='content')
    assert formatter(True).format(source, ['AI']).category == 'AI/Agents'
    assert formatter(False).format(source, ['AI']).category == 'General'


def test_pipeline_saves_categorized_note_and_job(tmp_path):
    vault = tmp_path / 'vault'
    (vault / 'Domain' / 'Modelos Mentais').mkdir(parents=True)
    settings = AppSettings()
    settings.obsidian.vault_path = str(vault)

    class Router:
        def scrape(self, url):
            return ScrapedSource(url=url, canonical_url=url, source_type=SourceType.web, title='A note', text='source')

    class Formatter:
        def format(self, source, existing_categories=None):
            assert existing_categories == ['Modelos Mentais']
            return NoteDraft(title=source.title, category='Modelos Mentais', summary='formatted', raw_content=source.text)

    jobs = JobStore(tmp_path / 'db')
    pipeline = CapturePipeline(settings, SecretStore(tmp_path / 'secrets'), jobs, Router(), formatter=Formatter())
    job = pipeline.capture_url('https://example.test/article')
    assert job.status.value == 'completed'
    assert job.category == 'Modelos Mentais'
    assert jobs.get_job(job.id).category == 'Modelos Mentais'
    assert (vault / 'Domain' / 'Modelos Mentais' / 'A note.md').is_file()
    pipeline.shutdown()

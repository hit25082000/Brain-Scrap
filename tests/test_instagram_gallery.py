from io import BytesIO
import json
from pathlib import Path

from PIL import Image
import pytest

from brain_scrap import AppSettings, CapturePipeline, JobStore
from brain_scrap.formatter import DeterministicFormatter
from brain_scrap.models import JobStatus
from brain_scrap.scrapers import instagram_media
from brain_scrap.scrapers.base import canonicalize_url
from brain_scrap.scrapers.instagram_scraper import InstagramScraper
from brain_scrap.storage.obsidian import ObsidianVaultStorage


CODE = 'DgazFlhFk_3'
URL = f'https://www.instagram.com/p/{CODE}/?img_index=5&evlk=azk5YTUwYTBpb2g4'
CDN = 'https://instagram.example.fbcdn.net/'


def embed(nodes, code=CODE):
    media = {'shortcode': code, '__typename': 'GraphSidecar', 'display_url': CDN + 'cover',
             'owner': {'username': 'creator'},
             'edge_media_to_caption': {'edges': [{'node': {'text': 'Legenda original'}}]},
             'edge_sidecar_to_children': {'edges': [{'node': node} for node in nodes]}}
    return json.dumps({'contextJSON': json.dumps({'gql_data': {'shortcode_media': media}})}).encode()


@pytest.fixture
def public_post(tmp_path, monkeypatch):
    responses = {}
    nodes = []
    for i in range(1, 6):
        buf = BytesIO()
        Image.new('RGB', (10, 10), (i * 20, 0, 0)).save(buf, 'JPEG')
        responses[CDN + str(i)] = buf.getvalue()
        nodes.append({'is_video': False, 'display_url': CDN + str(i)})
    responses[f'https://www.instagram.com/p/{CODE}/embed/captioned/'] = embed(nodes)
    monkeypatch.setattr(instagram_media, '_read', lambda client, url, limit: responses[url])
    settings = AppSettings()
    settings.obsidian.vault_path = str(tmp_path)
    pipe = CapturePipeline(settings, None, JobStore(tmp_path / 'db'), scraper_router=InstagramScraper(),
                           formatter=DeterministicFormatter())
    try:
        yield pipe, responses
    finally:
        pipe.shutdown()


def test_f9_slide_five_saves_each_photo_in_order_once(public_post):
    pipe, responses = public_post
    queued = pipe.submit_url(URL, 'hotkey', trigger_key='F9')
    pipe.shutdown()
    job = pipe.job_store.get_job(queued.id)
    assert job.status == JobStatus.completed and job.stage_message == 'created', job.error
    path = Path(job.saved_path)
    text = path.read_text(encoding='utf-8')
    assert 'Legenda original' in text and CDN not in text
    assert text.count('![Imagem') == 5
    positions = []
    for i in range(1, 6):
        link = f'Instagram-{CODE}/{i:02d}.jpg'
        positions.append(text.index(f'![Imagem {i} de 5]({link})'))
        assert (path.parent / link).read_bytes() == responses[CDN + str(i)]
    assert positions == sorted(positions)
    assert ObsidianVaultStorage(pipe._settings().obsidian).list_existing_categories() == ['General']
    responses.clear()
    second = pipe.capture_url(f'https://m.instagram.com/p/{CODE}/?img_index=1')
    assert second.stage_message == 'duplicate_skipped' and second.saved_path == job.saved_path
    assert path.read_text(encoding='utf-8') == text


def test_partial_capture_repaired_without_reformatting_or_overwriting_edits(public_post, monkeypatch):
    pipe, responses = public_post
    last = responses[CDN + '5']
    responses[CDN + '5'] = b'<html>login</html>'
    partial = pipe.capture_url(URL)
    assert partial.stage_message == 'partial_content', partial.error
    path = Path(partial.saved_path)
    original = path.read_bytes() + b'\r\nMy own notes'
    path.write_bytes(original)
    assert not list(path.parent.rglob('*.jpg')) and b'![Imagem' not in original
    monkeypatch.setattr(pipe.formatter, 'format', lambda *a, **kw: pytest.fail('Reformatted existing note'))
    responses[CDN + '5'] = last
    fixed = pipe.capture_url(canonicalize_url(URL))
    assert fixed.stage_message == 'updated' and fixed.saved_path == partial.saved_path, fixed.error
    updated = path.read_bytes()
    assert updated.startswith(original) and updated.count(b'![Imagem') == 5
    missing = path.parent / f'Instagram-{CODE}' / '05.jpg'
    missing.unlink()
    assert pipe.capture_url(URL).stage_message == 'updated'
    assert missing.read_bytes() == last and path.read_bytes() == updated


def test_only_attaches_to_matching_source_note(tmp_path):
    settings = AppSettings().obsidian
    settings.vault_path = str(tmp_path)
    path = tmp_path / 'Domain' / 'unrelated.md'
    path.parent.mkdir()
    original = '---\nurl: https://example.org/\n---\n' + URL
    path.write_text(original, encoding='utf-8')
    with pytest.raises(ValueError, match='outra publicação'):
        ObsidianVaultStorage(settings).attach_instagram_gallery(path, URL, [('jpg', b'data')])
    assert path.read_text(encoding='utf-8') == original and not list(tmp_path.rglob('*.jpg'))


def test_embed_ignores_other_posts_and_video_covers(monkeypatch):
    html = embed([], 'other') + embed([{'display_url': CDN+'1'}, {'display_url': CDN+'video', 'is_video': True}])
    monkeypatch.setattr(instagram_media, '_read', lambda *args: html)
    source = InstagramScraper().scrape(URL)
    assert source.media_urls == [CDN+'1'] and source.metadata['fallback_partial']
    assert source.canonical_url == f'https://instagram.com/p/{CODE}'


@pytest.mark.parametrize('url', ['http://a.fbcdn.net/x', 'https://a.fbcdn.net.invalid/x', 'https://127.0.0.1/'])
def test_reject_untrusted_image_urls(url):
    with pytest.raises(ValueError, match='host'):
        instagram_media.download_photos([url])


def test_gallery_update_with_annotation_through_api(public_post, monkeypatch):
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from brain_scrap.desktop.server import create_app
    from brain_scrap.secrets import SecretStore
    from types import SimpleNamespace
    pipe, responses = public_post
    last = responses[CDN + '5']; responses[CDN + '5'] = b'<html>login</html>'
    original = pipe.capture_url(URL)
    assert original.stage_message == 'partial_content'
    path = Path(original.saved_path)
    responses[CDN + '5'] = last
    monkeypatch.setattr(pipe, '_format_user_note', lambda note, _: note)
    store = SimpleNamespace(load=lambda: pipe._settings())
    client = TestClient(create_app(pipe, store, SecretStore(path.parent / 'fake-secrets'), pipe.job_store))
    response = client.post('/api/capture', json={'url':URL, 'note':'Nota do carrossel', 'submission_id':str(uuid4())})
    assert response.status_code == 200
    pipe.shutdown()
    result = pipe.job_store.get_job(response.json()['id'])
    assert result.status == JobStatus.completed and result.saved_path == str(path), result.error
    text = path.read_text(encoding='utf-8')
    assert text.splitlines().count('Nota do carrossel') == 1 and text.count('![Imagem') == 5
    assert len(list((Path(pipe._settings().obsidian.vault_path) / 'thoughts').glob('*.md'))) == 1

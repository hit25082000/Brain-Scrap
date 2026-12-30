import asyncio
from io import BytesIO
import json
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import httpx
import pytest
from fastapi.testclient import TestClient

from brain_scrap import AppSettings, CapturePipeline, JobStore, SettingsStore
from brain_scrap.__main__ import _dispatch_choice
from brain_scrap.desktop.capture_menu import OPTIONS
from brain_scrap.desktop.server import create_app
from brain_scrap.models import JobStatus, NoteDraft
from brain_scrap.scrapers import page_loader
from brain_scrap.scrapers.page_loader import PageError, PublicFetcher, RenderedPage, Resource
from brain_scrap.scrapers.website_downloader import WebsiteDownloader, full_markdown
from brain_scrap.storage.obsidian import ObsidianVaultStorage
from brain_scrap.storage.page_reference import page_file

URL = 'https://example.org/curso/'
DOC = """<!doctype html><html><head><title>Teste</title><link rel="stylesheet" href="/css/main.css">
<meta http-equiv="refresh" content="10;url=https://example.org/"></head>
<body onload="bad()"><nav><a href="/menu">Menu principal</a><a href="./inicio">Início</a></nav>
<main><h1>Domingo de sol</h1><p>São Paulo e <strong>Vitória</strong></p>
<img src="img.png" alt="Fachada" srcset="bad.png 2x"><div style="background:url(img.png)">Fundo</div>
<table><tr><th>Nome</th><th>Dia</th></tr><tr><td>Ana</td><td>2</td></tr></table>
<ul><li>Preparação</li><li>Pesquisa</li></ul><pre><code>print('ok')</code></pre>
<script src="/app.js">bad()</script><template>nunca incluir</template>
<a href="javascript:bad()">clique</a><input value="private"><section>Última seção</section>
</main><footer>Rodapé da página</footer></body></html>"""


def sample():
    resources = {}
    for path, kind, mime, data in [
        ('css/main.css', 'stylesheet', 'text/css', b'@import "more.css";a{background:url(../curso/img.png)}'),
        ('css/more.css', 'stylesheet', 'text/css', b'@font-face{src:url("/a.woff2")}'),
        ('a.woff2', 'font', 'font/woff2', b'font'), ('curso/img.png', 'image', 'image/png', b'image'),
        ('app.js', 'script', 'text/javascript', b'bad()')]:
        address = 'https://example.org/' + path
        resources[address] = Resource(address, data, mime, kind)
    return RenderedPage(URL, 'Teste', DOC, URL, resources, b'preview',
                        {'colors': ['#111122'], 'fonts': ['Inter']})


def test_markdown_keeps_whole_document_no_editor_cutoff():
    page = sample()
    page.html = page.html.replace('Última seção', 'x' * 125000 + 'Última seção')
    md = full_markdown(page)
    for text in ['[Menu principal](https://example.org/menu)', '[Início](https://example.org/curso/inicio)',
                 '# Domingo de sol', '**Vitória**', '![Fachada](https://example.org/curso/img.png)',
                 '| Ana | 2 |', '- Pesquisa', "print('ok')", 'Última seção', 'Rodapé da página']:
        assert text in md
    assert len(md) > 125000
    assert all(x not in md for x in ['bad()', 'nunca incluir', 'private', 'javascript:'])


def test_static_archive_rewrites_css_images_and_fonts(tmp_path):
    page = sample()
    package = WebsiteDownloader(page)
    path = tmp_path / 'site.zip'
    package.write_zip(path, full_markdown(page))
    with ZipFile(path) as z:
        assert z.testzip() is None
        assert {'index.html', 'manifest.json', 'pagina.md', 'previa.jpg'} <= set(z.namelist())
        html = z.read('index.html').decode()
        assert 'Content-Security-Policy' in html and 'script-src' in html
        assert not any(t in html for t in ['onload=', 'bad()', 'javascript:', '<script', 'srcset=', 'refresh', 'private'])
        assert package.paths[URL + 'img.png'] in html
        css = [z.read(name).decode() for name in z.namelist() if name.endswith('.css')]
        for address in [URL + 'img.png', 'https://example.org/a.woff2', 'https://example.org/css/more.css']:
            assert Path(package.paths[address]).name in ''.join(css)
        assert not any('assets/' in text for text in css)
        assert any(name.endswith('.js.txt') for name in z.namelist())
        assert not json.loads(z.read('manifest.json'))['warnings']


@pytest.fixture
def desk(tmp_path, monkeypatch):
    settings = AppSettings()
    settings.obsidian.vault_path = str(tmp_path)
    store = SettingsStore(tmp_path)
    store.save(settings)
    jobs = JobStore(tmp_path)
    secrets = Mock()
    secrets.get_secret.return_value = None
    secrets.get_secret_status.return_value = {}
    pipeline = CapturePipeline(store, secrets, jobs)
    monkeypatch.setattr(page_loader, 'load_page', lambda *a: sample())
    client = TestClient(create_app(pipeline, store, secrets, jobs), base_url='http://127.0.0.1:18765')
    try:
        yield settings, jobs, pipeline, client
    finally:
        pipeline.shutdown()
        jobs._db.close()


@pytest.mark.parametrize('mode', ['both', 'design', 'markdown'])
def test_page_modes_use_vault_and_download_without_ai(desk, mode):
    settings, jobs, pipeline, client = desk
    response = client.post('/api/capture-page', json={'url': URL, 'mode': mode})
    assert response.status_code == 200
    pipeline.shutdown()
    job = jobs.get_job(response.json()['id'])
    assert job.status == JobStatus.completed, job.error
    assert job.page_mode == mode and not job.formatted_by and not job.transcription_used
    note = Path(job.saved_path)
    assert note.parent.parent.name == 'Referências web'
    assert job.deep_link.startswith('obsidian://open?')
    route = '/api/jobs/' + job.id + '/page/'
    assert client.get(route + 'markdown').content == note.read_bytes()
    content = note.read_text(encoding='utf-8')
    assert content.count('\n# ') == 1
    if mode != 'design':
        assert '## Domingo de sol' in content
    assert ('Rodapé da página' in content) == (mode != 'design')
    assert ('#111122' in content and 'Inter' in content and 'previa.jpg' in content) == (mode != 'markdown')
    archive = client.get(route + 'zip')
    if mode == 'markdown':
        assert archive.status_code == 404 and not (note.parent / 'site.zip').exists()
    else:
        with ZipFile(BytesIO(archive.content)) as z:
            assert ('pagina.md' in z.namelist()) == (mode == 'both')
    assert client.get(route + 'other').status_code == 404
    assert client.get(route + 'markdown', headers={'Origin': 'https://example.org'}).status_code == 403
    settings.obsidian.vault_path = str(note.parent)
    assert page_file(settings, job, 'markdown') is None


def test_x_archive_saves_zip_and_plain_text_without_llm(desk, monkeypatch):
    from brain_scrap.scrapers import x_archive
    from brain_scrap.models import ScrapedSource, SourceType
    _, jobs, pipeline, client = desk
    url = 'https://x.com/abc/status/123/photo/2'
    source = ScrapedSource(url=url, canonical_url=url, source_type=SourceType.x_post,
                           title='Post', text='Title\n![external](https://example.com)\n<script>', scraper_used='fxtwitter')
    sample = x_archive.Archive('123', source, 'abc', {'foto-1.jpg': b'one', 'foto-2.jpg': b'two'},
        comments=[x_archive.Reply('456', '123', 'user', 'Can this work?', 3)], available=1, warnings=['Aviso'])
    monkeypatch.setattr(x_archive, 'load_archive', Mock(return_value=sample))
    assert client.post('/api/capture-page', json={'url': URL, 'mode': 'x_archive'}).status_code == 400
    result = client.post('/api/capture-page', json={'url': url, 'mode': 'x_archive'})
    pipeline.shutdown()
    job = jobs.get_job(result.json()['id'])
    assert job.status == JobStatus.completed and job.stage_message == 'page_partial'
    assert job.source_type == SourceType.x_post and not job.formatted_by
    route = '/api/jobs/' + job.id + '/page/'
    md = client.get(route + 'markdown').content
    assert b'<script>' not in md and b'![external]' not in md
    assert b'./foto-2.jpg' in md and b'https://x.com/user/status/456' in md
    with ZipFile(BytesIO(client.get(route + 'zip').content)) as package:
        assert package.read('post.md') == md
        assert package.read('foto-2.jpg') == (Path(job.saved_path).parent / 'foto-2.jpg').read_bytes() == b'two'
    assert jobs.find_completed_duplicate(url) is None


def test_menu_routes_and_hotkey_details(desk, monkeypatch):
    settings, jobs, pipeline, client = desk
    assert settings.desktop.menu_hotkey == 'F8'
    assert [opt[0] for opt in OPTIONS] == ['both', 'markdown', 'design', 'auto', 'transcript', 'x_archive', 'quick_note']
    common = pipeline, 'http://127.0.0.1:18765', 'F8'
    submit = Mock()
    monkeypatch.setattr(pipeline, 'submit_url', submit)
    _dispatch_choice(*common, 'auto', URL)
    submit.assert_called_once_with(URL, 'hotkey', trigger_key='F8')
    browser = Mock()
    monkeypatch.setattr('webbrowser.open', browser)
    _dispatch_choice(*common, 'quick_note', '')
    assert browser.call_args.args[0].endswith('/nota-rapida')
    _dispatch_choice(*common, 'transcript', 'https://www.youtube.com/watch?v=01234567890')
    assert '/transcricao#url=' in browser.call_args.args[0]
    job = _dispatch_choice(*common, 'both', URL)
    pipeline.shutdown()
    assert jobs.get_job(job.id).trigger_key == 'F8'
    settings.desktop.menu_hotkey = 'F10'
    assert client.put('/api/settings', json=settings.model_dump(mode='json')).status_code == 400


def test_snapshots_are_independent_of_regular_capture_and_each_other(desk):
    settings, jobs, pipeline, client = desk
    first = pipeline.submit_page(URL, 'both', trigger_key='F8')
    pipeline._pages.submit(lambda: None).result(10)
    assert not jobs.find_completed_duplicate(URL)
    old = Path(jobs.get_job(first.id).saved_path)
    before = old.read_bytes()
    normal = ObsidianVaultStorage(settings.obsidian)
    assert normal.list_existing_categories() == []
    draft = NoteDraft(title='Teste', source_metadata={'url': URL})
    receipt = normal.save_note(draft, 'nota da captura automática', URL)
    assert receipt.duplicate_action == 'created'
    assert Path(receipt.path_or_uri) != old
    second = pipeline.submit_page(URL)
    pipeline.shutdown()
    assert jobs.get_job(second.id).saved_path != str(old)
    assert old.read_bytes() == before


def test_queued_snapshots_are_scoped_to_mode_and_exact_location(desk, monkeypatch):
    _, jobs, pipeline, _ = desk
    monkeypatch.setattr(pipeline._pages, 'submit', Mock())
    first = pipeline.submit_page(URL + '#intro')
    assert pipeline.submit_page(URL + '#intro').id == first.id
    assert pipeline.submit_page(URL + '#later').id != first.id
    assert pipeline.submit_page(URL + '#intro', 'design').id != first.id
    assert not jobs.find_active_duplicate(URL + '#intro')
    post = pipeline.submit_page('https://x.com/a/status/42/photo/1', 'x_archive')
    assert pipeline.submit_page('https://twitter.com/a/status/42/photo/2', 'x_archive').id == post.id


def test_page_retry_preserves_mode_and_warns_on_missing_resources(desk, monkeypatch):
    _, jobs, pipeline, client = desk
    page = sample()
    page.resources.pop(URL + 'img.png')
    load = Mock(side_effect=[PageError('Não foi possível carregar a página.'), page])
    monkeypatch.setattr(page_loader, 'load_page', load)
    job = pipeline.submit_page(URL, 'design')
    pipeline._pages.submit(lambda: None).result(10)
    assert jobs.get_job(job.id).status == JobStatus.failed
    pipeline.retry_job(job.id)
    pipeline.shutdown()
    saved = jobs.get_job(job.id)
    assert saved.status == JobStatus.completed and saved.page_warnings
    assert saved.stage_message == 'page_partial' and saved.page_mode == 'design'
    assert load.call_count == 2


def test_invalid_capture_and_foreign_origins_do_not_queue(desk):
    _, jobs, _, client = desk
    for url in ('https://127.0.0.1/', 'file:///c:/temp', 'http://user:pass@example.org/'):
        assert client.post('/api/capture-page', json={'url': url}).status_code == 400
    assert client.post('/api/capture-page', json={'url': URL, 'mode': 'invalid'}).status_code == 422
    assert client.post('/api/capture-page', json={'url': URL}, headers={'Origin': 'https://example.org'}).status_code == 403
    assert jobs.list_jobs() == []


@pytest.mark.asyncio
async def test_public_fetcher_pins_and_validates_every_hop(monkeypatch):
    sent = []
    def handler(request):
        sent.append(request)
        return httpx.Response(302, headers={'location': 'http://127.0.0.1/blocked'})
    async def dns(*a, **kw):
        return [(None, None, None, '', ('93.184.216.34', 443))]
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', dns)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError):
            await PublicFetcher(client).get(URL, 'document', {'cookie': 'ignore', 'authorization': 'ignore'})
    assert len(sent) == 1 and sent[0].url.host == '93.184.216.34'
    assert sent[0].headers['host'] == 'example.org' and 'cookie' not in sent[0].headers
    assert 'authorization' not in sent[0].headers

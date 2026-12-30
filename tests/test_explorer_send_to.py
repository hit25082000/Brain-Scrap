from pathlib import Path
import zipfile

from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

from brain_scrap import AppSettings, CapturePipeline, JobStore, SecretStore
from brain_scrap.desktop.explorer_menu import KEY, install_explorer_menu, is_explorer_menu_installed, uninstall_explorer_menu
from brain_scrap.desktop.server import SettingsStore, create_app
from brain_scrap.formatter import DeterministicFormatter
from brain_scrap.models import JobStatus, ScrapedSource, SourceType, TranscriptResult
from brain_scrap.scrapers.file_extractor import FileExtractor, URLShortcut
from brain_scrap.storage import StorageRegistry


class Registry:
    def __init__(self): self.values = {}
    def set_value(self, key, name, value): self.values[(key, name)] = value
    def get_value(self, key, name=''): return self.values.get((key, name))
    def delete_tree(self, key):
        for item in list(self.values):
            if item[0] == key or item[0].startswith(key + '\\'):
                self.values.pop(item)


def test_extract_supported_documents_and_shortcut(tmp_path):
    text = tmp_path / 'plain.txt'; text.write_text('plain words', encoding='utf-8')
    markdown = tmp_path / 'note.md'; markdown.write_text('# Chosen title\nMarkdown words', encoding='utf-8')
    html = tmp_path / 'page.html'; html.write_text('<html><head><title>Page</title><script>hidden</script></head><body><h1>Readable</h1><p>HTML words</p></body></html>', encoding='utf-8')
    docx = tmp_path / 'doc.docx'
    with zipfile.ZipFile(docx, 'w') as archive:
        archive.writestr('word/document.xml', '<document><body><p><r><t>DOCX words</t></r></p></body></document>')
    pdf = tmp_path / 'doc.pdf'
    writer = PdfWriter(); page = writer.add_blank_page(width=100, height=100)
    stream = DecodedStreamObject(); stream.set_data(b'BT /F1 12 Tf 10 50 Td (PDF words) Tj ET')
    page[NameObject('/Contents')] = writer._add_object(stream)
    with pdf.open('wb') as stream: writer.write(stream)
    shortcut = tmp_path / 'site.url'; shortcut.write_text('[InternetShortcut]\nURL=https://example.com/article\n', encoding='utf-8')
    extractor = FileExtractor()
    assert extractor.extract(text).text == 'plain words'
    assert extractor.extract(markdown).title == 'Chosen title'
    assert 'HTML words' in extractor.extract(html).text and 'hidden' not in extractor.extract(html).text
    assert extractor.extract(docx).text == 'DOCX words'
    assert extractor.extract(pdf).source_type == SourceType.file
    assert extractor.extract(shortcut) == URLShortcut('https://example.com/article')


class FakeTranscription:
    def __init__(self): self.seen = []
    def transcribe(self, source):
        self.seen.append(source.metadata['file_path'])
        return TranscriptResult(text='Transcript words')


class FakeRouter:
    def scrape(self, url):
        return ScrapedSource(url=url, canonical_url=url, source_type=SourceType.web, title='Shortcut note', text='Shortcut content')


def make_pipeline(tmp_path, transcription=None):
    vault = tmp_path / 'vault'; vault.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault)
    jobs = JobStore(tmp_path / 'db')
    pipe = CapturePipeline(settings, SecretStore(tmp_path / 'secrets'), jobs, FakeRouter(), transcription, DeterministicFormatter())
    return pipe, vault


def test_capture_file_saves_category_and_routes_shortcut(tmp_path):
    pipe, vault = make_pipeline(tmp_path)
    path = tmp_path / 'capture.md'; path.write_text('# Local thought\nUseful source text', encoding='utf-8')
    job = pipe.capture_file(path)
    assert job.status == JobStatus.completed
    assert Path(job.saved_path) == vault / 'Domain' / 'General' / 'Local thought.md'
    assert 'Useful source text' in Path(job.saved_path).read_text(encoding='utf-8')
    shortcut = tmp_path / 'web.url'; shortcut.write_text('[InternetShortcut]\nURL=https://example.com/\n', encoding='utf-8')
    routed = pipe.capture_file(shortcut)
    assert routed.status == JobStatus.completed and routed.url == 'https://example.com/'
    pipe.shutdown()


def test_media_transcription_path_is_used(tmp_path):
    media = tmp_path / 'audio.mp3'; media.write_bytes(b'mock media')
    transcriber = FakeTranscription()
    pipe, _ = make_pipeline(tmp_path, transcriber)
    job = pipe.capture_file(media)
    assert job.status == JobStatus.completed and transcriber.seen == [str(media.resolve())]
    pipe.shutdown()


def test_explorer_menu_uses_mock_registry_and_creates_icon(tmp_path):
    registry = Registry()
    result = install_explorer_menu(tmp_path, tmp_path / 'data', registry_writer=registry)
    assert registry.values[(KEY, '')] == 'Enviar para Segundo Cérebro'
    assert is_explorer_menu_installed(registry)
    assert Path(result['icon']).is_file() and Path(result['icon']).stat().st_size > 0
    assert 'send-file "%1"' in registry.values[(KEY + '\\command', '')]
    uninstall_explorer_menu(registry)
    assert not is_explorer_menu_installed(registry)


class ApiPipeline:
    def __init__(self): self.called = None
    def submit_file(self, path, trigger):
        self.called = (path, trigger)
        from brain_scrap.models import CaptureJob
        return CaptureJob(url=path, trigger=trigger)


def test_capture_file_api_validates_and_submits(tmp_path):
    jobs = JobStore(tmp_path / 'db'); secrets = SecretStore(tmp_path / 'secrets')
    settings = SettingsStore(tmp_path / 'settings'); pipeline = ApiPipeline()
    client = TestClient(create_app(pipeline, settings, secrets, jobs))
    path = tmp_path / 'note.txt'; path.write_text('private local content', encoding='utf-8')
    response = client.post('/api/capture-file', json={'path': str(path), 'trigger': 'explorer'})
    assert response.status_code == 200 and pipeline.called == (str(path), 'explorer')
    assert client.post('/api/capture-file', json={'path': str(tmp_path / 'missing.txt')}).status_code == 400

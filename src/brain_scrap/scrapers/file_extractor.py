"""Extract readable content from local files selected in Explorer."""
from dataclasses import dataclass
from pathlib import Path
import re
import zipfile
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup

from ..models import ScrapedSource, SourceType

TEXT_EXTENSIONS = {'.txt', '.md', '.markdown', '.json', '.csv', '.srt', '.vtt', '.py', '.js', '.ts', '.tsx', '.jsx', '.html', '.htm', '.css', '.java', '.c', '.cpp', '.h', '.cs', '.go', '.rs', '.yaml', '.yml', '.toml', '.xml', '.log', '.sql', '.sh', '.ps1'}
MEDIA_EXTENSIONS = {'.mp3', '.mp4', '.m4a', '.wav', '.ogg', '.webm', '.mkv', '.mov', '.flac', '.aac'}


@dataclass(frozen=True)
class URLShortcut:
    url: str


class FileExtractor:
    def extract(self, file_path: str | Path) -> ScrapedSource | URLShortcut:
        path = Path(file_path).expanduser().resolve(strict=True)
        if not path.is_file():
            raise ValueError('Selected path is not a file')
        ext = path.suffix.lower()
        if ext == '.url':
            contents = self._read_text(path)
            match = re.search(r'^\s*URL\s*=\s*(.+?)\s*$', contents, re.I | re.M)
            if not match:
                raise ValueError('Internet Shortcut does not contain a URL= entry')
            return URLShortcut(match.group(1))
        title = path.stem
        if ext in TEXT_EXTENSIONS:
            contents = self._read_text(path)
            if ext in {'.html', '.htm'}:
                import trafilatura
                contents = trafilatura.extract(contents, output_format='markdown', include_links=True) or BeautifulSoup(contents, 'html.parser').get_text('\n', strip=True)
            if ext in {'.md', '.markdown'}:
                heading = re.search(r'^#\s+(.+?)\s*#*\s*$', contents, re.M)
                if heading:
                    title = heading.group(1).strip()
            return self._source(path, title, contents)
        if ext == '.pdf':
            from pypdf import PdfReader
            reader = PdfReader(str(path))
            text = '\n\n'.join((page.extract_text() or '') for page in reader.pages).strip()
            return self._source(path, title, text)
        if ext == '.docx':
            with zipfile.ZipFile(path) as archive:
                root = ET.fromstring(archive.read('word/document.xml'))
            paragraphs = []
            for paragraph in root.iter():
                if paragraph.tag.rsplit('}', 1)[-1] == 'p':
                    parts = [node.text or '' for node in paragraph.iter() if node.tag.rsplit('}', 1)[-1] == 't']
                    if parts:
                        paragraphs.append(''.join(parts))
            return self._source(path, title, '\n'.join(paragraphs))
        if ext in MEDIA_EXTENSIONS:
            return ScrapedSource(url=path.as_uri(), canonical_url=path.as_uri(), source_type=SourceType.file, title=title, text='', metadata={'file_path': str(path), 'media': True}, scraper_used='local-file')
        raise ValueError(f'Unsupported binary file type: {ext or "(no extension)"}')

    @staticmethod
    def _read_text(path: Path) -> str:
        data = path.read_bytes()
        for encoding in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        return data.decode('utf-8', errors='replace')

    @staticmethod
    def _source(path: Path, title: str, text: str) -> ScrapedSource:
        return ScrapedSource(url=path.as_uri(), canonical_url=path.as_uri(), source_type=SourceType.file, title=title, text=text, metadata={'file_path': str(path), 'filename': path.name}, scraper_used='local-file')

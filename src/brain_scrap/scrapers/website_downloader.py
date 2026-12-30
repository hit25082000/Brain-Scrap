"""Static design references and full-page Markdown.

Adapted from the local Design System / Site Desktop / Website-Downloader
(downloader.py): resource cache, URL-hashed filenames, CSS URL rewriting,
lazy loading and scroll unlock. Keep this port self-contained and offline.
"""
from hashlib import sha256
import json
from pathlib import PurePosixPath
import re
from urllib.parse import urljoin, urlsplit, urldefrag
from zipfile import ZIP_DEFLATED, ZipFile

from bs4 import BeautifulSoup
from markdownify import MarkdownConverter

from .page_loader import PageError, RenderedPage, Resource
from .web_scraper import _looks_like_placeholder


def absolute(base, value):
    try:
        if not value or not value.strip() or '\\' in value:
            return ''
        url = urljoin(base, value.strip())
        parts = urlsplit(url)
        if parts.scheme in ('http', 'https') and parts.hostname and parts.username is None:
            return url
    except ValueError:
        pass
    return ''


def _image_src(node):
    return node.get('data-brain-src') or node.get('data-src') or node.get('src')


def _page_soup(page):
    soup = BeautifulSoup(page.html, 'html.parser')
    for tag in soup.select('script, noscript, template, iframe, object, embed, base, meta, title'):
        tag.decompose()
    return soup


def _markdown_url(url):
    return (url.replace(' ', '%20').replace('(', '%28').replace(')', '%29')
            .replace('<', '%3C').replace('>', '%3E').replace('\n', '').replace('\r', ''))


def full_markdown(page: RenderedPage):
    """Convert the entire rendered body, including navigation and footer."""
    soup = _page_soup(page)
    for node in soup.select('style, link, svg, canvas, input, textarea, source, [hidden]'):
        node.decompose()
    for node in soup.select('a[href]'):
        link = absolute(page.base, node['href'])
        if link:
            node['href'] = _markdown_url(link)
        else:
            node.attrs.pop('href')
        node.attrs.pop('title', None)
    for node in soup.select('img, audio, video'):
        src = absolute(page.base, _image_src(node))
        if not src:
            node.replace_with(node.get('alt', ''))
            continue
        node['src'] = _markdown_url(src)
        node.attrs.pop('title', None)
        node.attrs.pop('poster', None)
    # Explicit block boundaries also keep adjacent menu items from running together.
    for node in soup.select('nav, header, main, section, aside, article, footer, details, summary, button'):
        node.name = 'div'
    for node in soup.select('a + a'):
        node.insert_before(' ')
    root = soup.body or soup
    text = MarkdownConverter(heading_style='ATX', bullets='-', table_infer_header=True,
                             strip_document='STRIP', autolinks=False).convert_soup(root).strip()
    if _looks_like_placeholder(text):
        raise PageError('A página não retornou conteúdo legível. Confira se ela exige login.')
    return text


_CSS_LINK = re.compile(r"""url\(\s*(?P<q>['"]?)(?P<url>.*?)(?P=q)\s*\)|@import\s+(['"])(?P<import>.*?)\3""", re.I)
_TYPES = {'text/css': '.css', 'image/png': '.png', 'image/webp': '.webp', 'image/jpeg': '.jpg',
          'image/gif': '.gif', 'image/avif': '.avif', 'image/svg+xml': '.svg', 'image/x-icon': '.ico',
          'font/woff': '.woff', 'font/woff2': '.woff2', 'font/ttf': '.ttf', 'font/otf': '.otf'}
_CSP = ("default-src 'none'; img-src 'self' data:; font-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "base-uri 'none'; form-action 'none'; object-src 'none'; script-src 'none'")


def _filename(url, resource: Resource):
    path = PurePosixPath(urlsplit(url).path)
    name = re.sub(r'[^a-zA-Z0-9_-]', '_', path.stem)[:30] or 'resource'
    suffix = _TYPES.get(resource.content_type.split(';')[0].lower().strip())
    if resource.kind == 'script':
        suffix = '.js.txt'  # Preserved for inspection only.
    elif resource.kind == 'stylesheet':
        suffix = '.css'
    elif not suffix:
        ext = path.suffix.lower()
        suffix = ext if ext in _TYPES.values() else '.bin'
    return f'assets/{name}_{sha256(url.encode()).hexdigest()[:12]}{suffix}'


class WebsiteDownloader:
    def __init__(self, page: RenderedPage):
        self.page = page
        self.paths = {url: _filename(url, res) for url, res in page.resources.items()}
        self.cache = {res.url: self.paths[url] for url, res in page.resources.items()}
        self.cache.update(self.paths)
        self.missing = set()

    def _get_resource(self, value, base):
        if not value:
            return ''
        if value.startswith(('#', 'data:image/', 'data:font/', 'data:application/font')):
            return value
        url, fragment = urldefrag(absolute(base, value))
        if url in self.cache:
            return self.cache[url] + ('#' + fragment if fragment else '')
        if url:
            self.missing.add(url)
        return ''

    def _rewrite_css_urls(self, css, base, external=False):
        def replace(match):
            value = match['url'] or match['import'] or ''
            local = self._get_resource(value.strip(), base)
            if external:
                local = local.removeprefix('assets/')
            prefix = '@import ' if match['import'] is not None else ''
            return prefix + 'url("' + local.replace('"', '%22') + '")'
        return _CSS_LINK.sub(replace, css)

    def _offline_html(self):
        soup = _page_soup(self.page)
        if not soup.html or not soup.head:
            raise PageError('Não foi possível reconstruir o HTML desta página.')
        for tag in soup.select('source, track'):
            tag.decompose()
        for tag in soup.find_all(True):
            if tag.name == 'link' and 'stylesheet' not in tag.get('rel', []):
                tag.decompose()
                continue
            if tag.name == 'style' and tag.string:
                tag.string.replace_with(self._rewrite_css_urls(str(tag.string), self.page.base))
            if tag.has_attr('style'):
                tag['style'] = self._rewrite_css_urls(tag['style'], self.page.base)
            if tag.name == 'img':
                tag['src'] = _image_src(tag) or ''
                tag['loading'] = 'eager'
            for attr in list(tag.attrs):
                if attr.lower().startswith('on') or attr in ('data-brain-src', 'srcset', 'imagesrcset', 'integrity',
                        'crossorigin', 'ping', 'action', 'formaction', 'autofocus', 'autoplay', 'nonce', 'srcdoc'):
                    del tag[attr]
                elif attr == 'href' and tag.name in ('a', 'area'):
                    value = tag[attr]
                    tag[attr] = value if value.startswith('#') else absolute(self.page.base, value)
                    tag['rel'] = 'noopener noreferrer'
                elif attr in ('src', 'href', 'poster', 'xlink:href', 'background'):
                    tag[attr] = self._get_resource(tag[attr], self.page.base)
            if tag.name in ('input', 'select', 'button', 'textarea'):
                tag.attrs.pop('value', None)
                tag['disabled'] = ''
        soup.head.insert(0, soup.new_tag('meta', attrs={'http-equiv': 'Content-Security-Policy', 'content': _CSP}))
        soup.head.insert(0, soup.new_tag('meta', charset='utf-8'))
        title = soup.new_tag('title')
        title.string = self.page.title
        soup.head.append(title)
        style = soup.new_tag('style')
        style.string = 'html, body {overflow-y:auto!important;scroll-behavior:auto!important;height:auto!important}'
        soup.head.append(style)
        return str(soup)

    def write_zip(self, path, markdown=None):
        page = self.page
        with ZipFile(path, 'x', compression=ZIP_DEFLATED, compresslevel=3) as archive:
            archive.writestr('index.html', self._offline_html())
            files = []
            for url, resource in page.resources.items():
                name = self.paths[url]
                body = resource.body
                if resource.kind == 'stylesheet':
                    body = self._rewrite_css_urls(body.decode('utf-8', errors='replace'), resource.url, True).encode()
                archive.writestr(name, body)
                files.append({'file': name, 'bytes': len(body), 'kind': resource.kind})
            if markdown:
                archive.writestr('pagina.md', markdown + '\n')
            if page.screenshot:
                archive.writestr('previa.jpg', page.screenshot)
            if self.missing:
                page.warnings.append(f'Recursos referenciados que o navegador não carregou: {len(self.missing)}.')
            manifest = {'url': page.url, 'title': page.title, 'design': page.design, 'files': files,
                        'warnings': page.warnings, 'format': 'HTML estático. Scripts originais em .js.txt para consulta.'}
            archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))

import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from .base import ScraperProvider, URLClassifier
from .apify_client import ApifyError
from .jina_reader import JinaReader, ReaderError
from ..models import ScrapedSource, SourceType
from ..config import ApifySettings


class UnsafeRedirectError(ValueError):
    pass


def _looks_like_placeholder(text):
    normalized = ' '.join(text.lower().split()).strip(' .©')
    if not normalized:
        return True
    if len(normalized) < 160 and any(phrase in normalized for phrase in (
        'you need to enable javascript to run this app',
        'enable javascript and cookies to continue',
        'javascript is required to view this page',
    )):
        return True
    return normalized in ('log in', 'sign in', 'login', 'instagram from meta') or bool(re.fullmatch(r'\d{4} instagram from meta', normalized))


class WebScraper(ScraperProvider):
    def __init__(self, apify=None, settings=None, client=None, *, reader=None, use_jina=True):
        self.apify, self.settings = apify, settings or ApifySettings()
        self.client = client or httpx.Client(timeout=20, follow_redirects=False, trust_env=False)
        self.reader, self.use_jina = reader or JinaReader(), use_jina

    def _fetch_public_page(self, url):
        current = url
        for hop in range(6):
            try:
                URLClassifier.validate(current, resolve=True)
                parts = urlsplit(current)
                host = parts.hostname
                port = parts.port or (443 if parts.scheme == 'https' else 80)
                addresses = [ipaddress.ip_address(i[4][0]) for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
                if not addresses or any(not address.is_global for address in addresses):
                    raise ValueError('Unsafe address')
            except (ValueError, OSError) as exc:
                if hop:
                    raise UnsafeRedirectError('Redirect points to an invalid or non-public address') from exc
                raise
            ip = addresses[0]
            netloc = ('[' + str(ip) + ']' if ip.version == 6 else str(ip)) + (':' + str(parts.port) if parts.port else '')
            pinned = urlunsplit((parts.scheme, netloc, parts.path, parts.query, ''))
            response = self.client.get(pinned, headers={'Host': parts.netloc}, extensions={'sni_hostname': host}, follow_redirects=False)
            if response.is_redirect:
                location = response.headers.get('location')
                if not location:
                    raise UnsafeRedirectError('Redirect has no destination')
                if hop == 5:
                    raise UnsafeRedirectError('Too many redirects')
                current = urljoin(current, location)
                continue
            response.raise_for_status()
            return response
        raise ValueError('Too many redirects')

    def scrape(self, url):
        URLClassifier.validate(url, resolve=True)
        if self.apify and self.settings.enabled:
            try:
                items = self.apify.run_actor(self.settings.web_actor, {'startUrls': [{'url': url}], 'maxCrawlPages': 1, 'maxCrawlDepth': 0, 'ignoreCanonicalUrl': True})
                item = items[0] if items and isinstance(items[0], dict) else {}
                text = item.get('text') or item.get('markdown') or ''
                metadata = item.get('metadata') if isinstance(item.get('metadata'), dict) else {}
                if isinstance(text, str) and not _looks_like_placeholder(text):
                    return ScrapedSource(url=url, canonical_url=url, source_type=SourceType.web, title=metadata.get('title') or url, text=text, metadata=metadata, scraper_used='apify')
            except ApifyError:
                if not self.settings.fallback_without_apify:
                    raise
        if not self.settings.fallback_without_apify:
            raise ValueError('No web content')

        local_error = None
        try:
            response = self._fetch_public_page(url)
            soup = BeautifulSoup(response.text, 'html.parser')
            title = soup.title.get_text(strip=True) if soup.title else url
            for node in soup(['script', 'style', 'nav', 'footer']):
                node.decompose()
            import trafilatura
            text = trafilatura.extract(response.text, output_format='markdown', include_links=True) or soup.get_text(' ', strip=True)
            if not _looks_like_placeholder(text):
                return ScrapedSource(url=url, canonical_url=url, source_type=SourceType.web, title=title, text=text, scraper_used='httpx')
            local_error = ValueError('Page has no readable content')
        except UnsafeRedirectError:
            raise
        except (httpx.HTTPError, OSError, ValueError) as exc:
            local_error = exc

        reader_error = None
        if self.use_jina:
            try:
                data = self.reader.read(url)
                text = data['content'].strip()
                if not _looks_like_placeholder(text):
                    return ScrapedSource(url=url, canonical_url=url, source_type=SourceType.web, title=data['title'] or url, text=text, metadata={'fallback_partial': data.get('partial', False)}, scraper_used='jina')
            except ReaderError as exc:
                reader_error = str(exc)
        detail = f' ({reader_error})' if reader_error else ''
        raise ValueError('Unable to retrieve readable web content' + detail) from local_error

"""Optional public-page fallback. Never forwards browser or provider credentials."""

from urllib.parse import parse_qsl, urlsplit, urlunsplit

import httpx

from .base import URLClassifier


class ReaderError(ValueError):
    pass


class JinaReader:
    MAX_CONTENT_CHARS = 1_000_000

    def __init__(self, client=None):
        self.client = client or httpx.Client(timeout=25, follow_redirects=False, trust_env=False)

    def read(self, url):
        URLClassifier.validate(url, resolve=True)
        parts = urlsplit(url)
        sensitive = ('token', 'password', 'passwd', 'secret', 'signature', 'credential', 'apikey', 'authorization')
        for key, _ in parse_qsl(parts.query, keep_blank_values=True):
            normalized = key.lower().replace('_', '').replace('-', '')
            if normalized in ('code', 'session', 'sig', 'key') or any(term in normalized for term in sensitive):
                raise ReaderError('URL contains a sensitive query parameter; not sent to Jina')
        # Fragments are browser-local and must not be shared with the reader.
        public_url = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ''))
        try:
            response = self.client.post('https://r.jina.ai/', json={'url': public_url}, headers={'Accept': 'application/json'}, follow_redirects=False)
            response.raise_for_status()
            payload = response.json()
            data = payload.get('data') if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                raise ReaderError('Jina returned an invalid response')
            target_status = data.get('httpStatus')
            if isinstance(target_status, int) and target_status >= 400:
                raise ReaderError(f'Jina could not access the source (HTTP {target_status})')
            content = data.get('content')
            if not isinstance(content, str):
                content = ''
            return {
                'title': data.get('title') if isinstance(data.get('title'), str) else '',
                'description': data.get('description') if isinstance(data.get('description'), str) else '',
                'content': content[:self.MAX_CONTENT_CHARS],
                'partial': len(content) > self.MAX_CONTENT_CHARS or bool(data.get('warning')),
            }
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            if isinstance(exc, ReaderError):
                raise
            raise ReaderError('Jina Reader could not retrieve the page') from exc

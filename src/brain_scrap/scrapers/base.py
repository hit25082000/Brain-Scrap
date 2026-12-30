from abc import ABC, abstractmethod
import ipaddress
import re
import socket
from urllib.parse import urlsplit, urlunsplit, parse_qs, parse_qsl, urlencode
from ..models import SourceType, ScrapedSource


def instagram_post_code(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.hostname not in ('instagram.com', 'www.instagram.com', 'm.instagram.com'):
        return None
    match = re.fullmatch(r'/p/([A-Za-z0-9_-]{1,64})/?', parts.path)
    return match[1] if match else None


def canonicalize_url(url: str) -> str:
    """Normalize equivalent source URLs while retaining meaningful query values."""
    value = url.strip()
    parts = urlsplit(value)
    host = (parts.hostname or '').lower().rstrip('.')
    if host.startswith('www.'):
        host = host[4:]
    if host == 'twitter.com' or host.endswith('.twitter.com'):
        host = 'x.com'
    path = parts.path or '/'
    if code := instagram_post_code(value):
        # The selected slide and sharing parameters do not identify a different post.
        return f'https://instagram.com/p/{code}'
    query_items = parse_qsl(parts.query, keep_blank_values=True)
    if host == 'youtu.be' and path.strip('/'):
        video_id = path.strip('/').split('/')[0]
        return urlunsplit(('https', 'youtube.com', '/watch', urlencode([('v', video_id)]), ''))
    if host == 'youtube.com' and path == '/watch':
        video_id = next((v for k, v in query_items if k == 'v'), None)
        if video_id:
            query_items = [('v', video_id)]
    tracking = {'fbclid', 'si', 's', 't', 'feature'}
    query_items = [(k, v) for k, v in query_items if not k.lower().startswith('utm_') and k.lower() not in tracking]
    path = path.rstrip('/') or '/'
    return urlunsplit((parts.scheme.lower() or 'https', host, path, urlencode(query_items), ''))

class URLClassifier:
    @staticmethod
    def validate(url: str, resolve: bool = False) -> str:
        try:
            p = urlsplit(url)
            host = p.hostname
            port = p.port
            if p.scheme.lower() not in ('http', 'https') or not host or p.username is not None or p.password is not None or any(ord(c) < 33 for c in url) or '\\' in url:
                raise ValueError('Invalid HTTP URL')
            host = host.rstrip('.').lower()
            if host == 'localhost' or host.endswith(('.localhost', '.local')):
                raise ValueError('Local address is forbidden')
            try:
                addresses = [ipaddress.ip_address(host)]
            except ValueError:
                if resolve:
                    addresses = [ipaddress.ip_address(i[4][0]) for i in socket.getaddrinfo(host, port or (443 if p.scheme == 'https' else 80), type=socket.SOCK_STREAM)]
                    if not addresses: raise ValueError('Host does not resolve')
                else:
                    addresses = []
            if any(not a.is_global for a in addresses): raise ValueError('Non-public address is forbidden')
            return url
        except (ValueError, UnicodeError, socket.gaierror) as exc:
            raise ValueError('Invalid or unsafe URL') from exc

    @classmethod
    def classify(cls, url: str) -> SourceType:
        cls.validate(url)
        p = urlsplit(url); host = p.hostname.lower().rstrip('.'); path = p.path.lower()
        if host in ('x.com', 'www.x.com', 'twitter.com', 'www.twitter.com', 'mobile.twitter.com'):
            if re.search(r'/(?:i/)?article(?:s)?/', path): return SourceType.x_article
            if re.search(r'/status/\d+', path):
                return SourceType.x_thread if 'thread' in parse_qs(p.query) or '/thread' in path else SourceType.x_post
        if host in ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtu.be', 'www.youtu.be'):
            if (host.endswith('youtu.be') and path.strip('/')) or (path == '/watch' and parse_qs(p.query).get('v')) or re.match(r'^/(shorts|live)/[^/]+', path): return SourceType.youtube
        if host in ('instagram.com', 'www.instagram.com', 'm.instagram.com'):
            if re.match(r'^/(?:p|reel|reels|tv)/[^/]+', path): return SourceType.instagram
        return SourceType.web

class ScraperProvider(ABC):
    @abstractmethod
    def scrape(self, url: str) -> ScrapedSource: ...

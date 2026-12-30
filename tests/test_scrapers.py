import httpx
import pytest
from brain_scrap.models import SourceType
from brain_scrap.scrapers.base import URLClassifier
from brain_scrap.scrapers.apify_client import ApifyClient, ApifyRunError

@pytest.fixture(autouse=True)
def disable_live_alternate_captions(monkeypatch):
    monkeypatch.setattr('brain_scrap.scrapers.youtube_scraper._alternate_captions', lambda *args: None)

@pytest.mark.parametrize('url,expected', [
 ('https://x.com/a/status/123', SourceType.x_post),
 ('https://x.com/a/status/123?thread=1', SourceType.x_thread),
 ('https://x.com/i/article/123', SourceType.x_article),
 ('https://youtu.be/abc', SourceType.youtube),
 ('https://youtube.com/live/abc', SourceType.youtube),
 ('https://youtube.com/shorts/abc', SourceType.youtube),
 ('https://youtube.com/watch?v=abc', SourceType.youtube),
 ('https://www.instagram.com/reel/ABC123/', SourceType.instagram),
 ('https://instagram.com/p/ABC123/', SourceType.instagram),
 ('https://example.com/', SourceType.web),
])
def test_classification(url, expected):
    assert URLClassifier.classify(url) == expected

@pytest.mark.parametrize('url', ['file:///etc/passwd', 'http://127.0.0.1', 'http://[::1]', 'http://localhost', 'https://user@example.com', 'http://169.254.169.254'])
def test_unsafe_urls(url):
    with pytest.raises(ValueError): URLClassifier.classify(url)

def test_apify_run_and_dataset():
    requests = []
    def handler(request):
        requests.append(request)
        if request.method == 'POST': return httpx.Response(201, json={'data': {'id': 'r', 'status': 'RUNNING'}})
        if '/actor-runs/' in request.url.path: return httpx.Response(200, json={'data': {'id': 'r', 'status': 'SUCCEEDED', 'defaultDatasetId': 'd'}})
        return httpx.Response(200, json=[{'text':'ok'}])
    client = httpx.Client(transport=httpx.MockTransport(handler))
    apify = ApifyClient('fake', client=client, poll_interval=0)
    assert apify.run_actor('owner/actor', {'x': 1}) == [{'text':'ok'}]
    assert '/acts/owner~actor/runs' in requests[0].url.path
    assert requests[0].url.params['waitForFinish']

def test_failed_run():
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={'data': {'status':'FAILED'}})))
    with pytest.raises(ApifyRunError): ApifyClient('fake', client=client).run_actor('owner/actor', {})

def test_x_syndication_fallback():
    from brain_scrap.scrapers.x_scraper import XScraper
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={'text':'A post', 'user':{'name':'Author'}})))
    result = XScraper(client=client).scrape('https://x.com/a/status/123')
    assert result.text == 'A post' and result.author == 'Author'
    assert result.scraper_used == 'x_fallback'


def test_x_uses_fxtwitter_when_apify_returns_no_results():
    from brain_scrap.scrapers.x_scraper import XScraper
    class Apify:
        def run_actor(self, actor, actor_input):
            return [{'noResults': True}]
    requests = []
    def handler(request):
        requests.append(request)
        assert request.url.host == 'api.fxtwitter.com'
        assert request.url.path == '/status/123'
        assert request.headers['user-agent'] == 'Brain-Scrap/0.1'
        assert 'authorization' not in request.headers
        return httpx.Response(200, json={'tweet': {'text': 'long post ' * 100, 'author': {'name': 'Author'}}})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = XScraper(Apify(), client=client).scrape('https://x.com/user/status/123')
    assert result.scraper_used == 'fxtwitter'
    assert result.author == 'Author' and result.text == 'long post ' * 100
    assert result.canonical_url == 'https://x.com/i/status/123'
    assert result.metadata['fallback_partial'] is False
    assert len(requests) == 1


def test_x_fxtwitter_extracts_article_blocks_and_embedded_markdown():
    from brain_scrap.scrapers.x_scraper import XScraper
    payload = {'tweet': {'text': 'Post intro', 'author': {'name': 'Author'}, 'article': {
        'title': 'Article title', 'content': {
            'blocks': [
                {'type': 'header-two', 'text': 'Heading'},
                {'type': 'unstyled', 'text': 'Article paragraph'},
                {'type': 'unordered-list-item', 'text': 'Point'},
                {'type': 'atomic', 'text': ' ', 'entityRanges': [{'key': 0}]},
            ],
            'entityMap': [{'key': '0', 'value': {'type': 'MARKDOWN', 'data': {'markdown': 'Embedded **content**'}}}],
        },
    }}}
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)))
    result = XScraper(client=client).scrape('https://x.com/user/status/123')
    assert result.title == 'Article title'
    assert result.text == 'Post intro\n\nArticle title\n\n## Heading\n\nArticle paragraph\n\n- Point\n\nEmbedded **content**'
    assert result.metadata['fallback_partial'] is False


def test_x_article_preview_does_not_become_a_complete_note():
    from brain_scrap.scrapers.x_scraper import XScraper
    def handler(request):
        assert request.url.host == 'api.fxtwitter.com'
        return httpx.Response(200, json={'tweet': {'text': 'Preview only', 'article': {'title': 'Article'}}})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ValueError, match='article detected, but its full text is unavailable'):
        XScraper(client=client).scrape('https://x.com/user/status/123')


def test_x_oembed_uses_current_host_and_marks_content_partial():
    from brain_scrap.scrapers.x_scraper import XScraper
    seen = []
    def handler(request):
        seen.append(request.url.host)
        if request.url.host == 'api.fxtwitter.com':
            return httpx.Response(503)
        if request.url.host == 'cdn.syndication.twimg.com':
            return httpx.Response(200, json={})
        assert request.url.host == 'publish.x.com'
        return httpx.Response(200, json={'html': '<blockquote>Public preview</blockquote>', 'author_name': 'Author'})
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    result = XScraper(client=client).scrape('https://x.com/user/status/123')
    assert seen == ['api.fxtwitter.com', 'cdn.syndication.twimg.com', 'publish.x.com']
    assert result.text == 'Public preview' and result.author == 'Author'
    assert result.metadata['fallback_partial'] is True


def test_x_no_results_message_keeps_apify_context():
    from brain_scrap.config import ApifySettings
    from brain_scrap.scrapers.x_scraper import XScraper
    class Apify:
        def run_actor(self, actor, actor_input): return [{'noResults': True}]
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    with pytest.raises(ValueError, match='Apify returned no X content; public fallbacks unavailable'):
        XScraper(Apify(), ApifySettings(enabled=True), client=client).scrape('https://x.com/user/status/123')


def test_x_article_with_missing_embedded_content_is_marked_partial():
    from brain_scrap.scrapers.x_scraper import XScraper
    payload = {'tweet': {'text': 'Intro', 'article': {'title': 'Article', 'content': {'blocks': [
        {'type': 'unstyled', 'text': 'Body'}, {'type': 'atomic', 'entityRanges': [{'key': 1}]},
    ]}}}}
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)))
    result = XScraper(client=client).scrape('https://x.com/user/status/123')
    assert '[Embedded content unavailable]' in result.text
    assert result.metadata['fallback_partial'] is True

def test_web_rejects_private_dns(monkeypatch):
    import socket
    from brain_scrap.scrapers.web_scraper import WebScraper
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.1', 443))])
    with pytest.raises(ValueError): WebScraper().scrape('https://example.com/')

def test_web_fallback_pins_address(monkeypatch):
    import socket
    from brain_scrap.scrapers.web_scraper import WebScraper
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))])
    def handler(request):
        assert request.url.host == '93.184.216.34'
        assert request.headers['host'] == 'example.com'
        return httpx.Response(200, text='<html><title>Page</title><body>Useful page content</body></html>')
    result = WebScraper(client=httpx.Client(transport=httpx.MockTransport(handler))).scrape('https://example.com/')
    assert result.title == 'Page' and 'Useful page content' in result.text

def test_router_dispatch():
    from brain_scrap.scrapers.router import ScraperRouter
    class Fake:
        def scrape(self, url): return 'youtube'
    router = ScraperRouter(); router.youtube = Fake()
    assert router.scrape('https://youtu.be/abc') == 'youtube'

@pytest.mark.parametrize(('raw','expected'), [
    ('https://www.twitter.com/status/123/?utm_source=feed&fbclid=abc', 'https://x.com/status/123'),
    ('https://youtu.be/abc123?si=share&t=10', 'https://youtube.com/watch?v=abc123'),
    ('https://www.example.com/article/?utm_campaign=x&keep=1#section', 'https://example.com/article?keep=1'),
])
def test_canonicalize_url(raw, expected):
    from brain_scrap.scrapers.base import canonicalize_url
    assert canonicalize_url(raw) == expected

@pytest.mark.parametrize('ext,body,expected', [
    ('vtt', 'WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello &amp; <b>world</b>\n', 'Hello & world'),
    ('json3', '{"events":[{"segs":[{"utf8":"Hello "},{"utf8":"world"}]}]}', 'Hello world'),
    ('srv1', '<transcript><text start="0">Hello &amp; world</text></transcript>', 'Hello & world'),
])
def test_youtube_fallback_downloads_captions(monkeypatch, ext, body, expected):
    import io
    import yt_dlp
    from brain_scrap.scrapers.youtube_scraper import YouTubeScraper
    class FakeYDL:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def extract_info(self, url, download=False):
            return {'title':'Video', 'automatic_captions': {'en':[{'ext':ext, 'url':'https://example.com/captions'}]}}
        def urlopen(self, url): return io.BytesIO(body.encode())
    class Apify:
        def run_actor(self, *args): return [{'title':'Apify video', 'description':'Description'}]
    monkeypatch.setattr(yt_dlp, 'YoutubeDL', FakeYDL)
    from brain_scrap.config import ApifySettings
    result = YouTubeScraper(Apify(), ApifySettings(enabled=True, use_for_youtube=True)).scrape('https://youtu.be/abc')
    assert result.raw_transcript == expected
    assert result.title == 'Apify video'


def test_youtube_caption_rate_limit_falls_back_to_audio(monkeypatch):
    import yt_dlp
    from yt_dlp.networking.exceptions import HTTPError
    from brain_scrap.scrapers.youtube_scraper import YouTubeScraper
    class Response:
        status = 429
        reason = 'Too Many Requests'
        headers = {}
    class FakeYDL:
        calls = 0
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def extract_info(self, url, download=False):
            return {'title': 'Video', 'subtitles': {'en': [{'ext': 'vtt', 'url': 'https://example.com/caption'}, {'ext': 'json3', 'url': 'https://example.com/other'}]}}
        def urlopen(self, url):
            FakeYDL.calls += 1
            raise HTTPError(Response())
    monkeypatch.setattr(yt_dlp, 'YoutubeDL', FakeYDL)
    source = YouTubeScraper().scrape('https://youtu.be/abc')
    assert source.title == 'Video' and source.raw_transcript is None
    assert FakeYDL.calls == 1


def test_youtube_uses_original_language_instead_of_first_translated_caption(monkeypatch):
    import io
    import yt_dlp
    from brain_scrap.scrapers.youtube_scraper import YouTubeScraper

    class FakeYDL:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def extract_info(self, url, download=False):
            return {'title': 'Video', 'automatic_captions': {
                'ab': [{'ext': 'vtt', 'url': 'translated'}],
                'pt-orig': [{'ext': 'vtt', 'url': 'original'}],
            }}
        def urlopen(self, url):
            assert url == 'original'
            return io.BytesIO('WEBVTT\n\nOlá mundo'.encode())

    monkeypatch.setattr(yt_dlp, 'YoutubeDL', FakeYDL)
    assert YouTubeScraper().scrape('https://youtu.be/abc').raw_transcript == 'Olá mundo'


def test_youtube_does_not_guess_when_caption_language_is_ambiguous(monkeypatch):
    import yt_dlp
    from brain_scrap.scrapers.youtube_scraper import YouTubeScraper

    class FakeYDL:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def extract_info(self, url, download=False):
            return {'title': 'Video', 'automatic_captions': {'ab': [], 'pt': []}}
        def urlopen(self, url): raise AssertionError('Ambiguous captions should not be fetched')

    monkeypatch.setattr(yt_dlp, 'YoutubeDL', FakeYDL)
    assert YouTubeScraper().scrape('https://youtu.be/abc').raw_transcript is None


def test_youtube_skips_apify_by_default(monkeypatch):
    import yt_dlp
    from brain_scrap.scrapers.youtube_scraper import YouTubeScraper
    from brain_scrap.config import ApifySettings
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_APIFY_TOKEN', 'fake')
    class Apify:
        def run_actor(self, *args): pytest.fail('Apify must not run')
    class YDL:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def extract_info(self, *args, **kwargs): return {'title': 'Video'}
    monkeypatch.setattr(yt_dlp, 'YoutubeDL', YDL)
    result = YouTubeScraper(Apify(), ApifySettings(fallback_without_apify=False)).scrape('https://youtu.be/abc')
    assert result.title == 'Video' and result.raw_transcript is None

import httpx
import pytest

from brain_scrap.config import ApifySettings
from brain_scrap.models import SourceType


@pytest.fixture
def public_dns(monkeypatch):
    import socket
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443)),
    ])


def test_jina_reader_sends_only_public_url_and_removes_fragment(public_dns):
    from brain_scrap.scrapers.jina_reader import JinaReader
    def handler(request):
        import json
        assert request.url.host == 'r.jina.ai'
        assert json.loads(request.content) == {'url': 'https://example.com/story?item=1'}
        assert 'authorization' not in request.headers and 'cookie' not in request.headers
        return httpx.Response(200, json={'data': {'title': 'Story', 'content': 'Page text', 'httpStatus': 200}})
    reader = JinaReader(httpx.Client(transport=httpx.MockTransport(handler)))
    result = reader.read('https://example.com/story?item=1#private-fragment')
    assert result['title'] == 'Story' and result['content'] == 'Page text'


def test_jina_reader_refuses_sensitive_query_and_failed_target(public_dns):
    from brain_scrap.scrapers.jina_reader import JinaReader, ReaderError
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={'data': {'httpStatus': 403, 'content': 'Please sign in'}})
    reader = JinaReader(httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ReaderError, match='sensitive'):
        reader.read('https://example.com/story?access_token=secret')
    assert not calls
    with pytest.raises(ReaderError, match='HTTP 403'):
        reader.read('https://example.com/story')


def test_web_follows_public_redirect_and_pins_each_host(public_dns):
    from brain_scrap.scrapers.web_scraper import WebScraper
    requests = []
    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(302, headers={'Location': 'https://other.example/article'})
        return httpx.Response(200, text='<title>Article</title><main><p>Useful article text.</p></main>')
    scraper = WebScraper(client=httpx.Client(transport=httpx.MockTransport(handler)), use_jina=False)
    result = scraper.scrape('https://example.com/start')
    assert result.title == 'Article' and 'Useful article text' in result.text
    assert [request.headers['host'] for request in requests] == ['example.com', 'other.example']
    assert all(request.url.host == '93.184.216.34' for request in requests)


def test_web_never_follows_private_redirect_or_sends_it_to_reader(public_dns):
    from brain_scrap.scrapers.web_scraper import WebScraper, UnsafeRedirectError
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(302, headers={'Location': 'http://127.0.0.1/private'})
    class Reader:
        def read(self, url): pytest.fail('Unsafe redirect must not be sent to Jina')
    scraper = WebScraper(client=httpx.Client(transport=httpx.MockTransport(handler)), reader=Reader())
    with pytest.raises(UnsafeRedirectError):
        scraper.scrape('https://example.com/start')
    assert len(calls) == 1


def test_web_javascript_shell_uses_jina(public_dns):
    from brain_scrap.scrapers.web_scraper import WebScraper
    class Reader:
        def read(self, url): return {'title': 'Rendered', 'content': '# Real content\n\nA useful paragraph.', 'partial': False}
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text='<body>You need to enable JavaScript to run this app</body>')))
    result = WebScraper(client=client, reader=Reader()).scrape('https://example.com/app')
    assert result.scraper_used == 'jina' and 'useful paragraph' in result.text


def test_web_login_placeholder_is_not_saved_as_content(public_dns):
    from brain_scrap.scrapers.web_scraper import WebScraper
    class Reader:
        def read(self, url): return {'title': 'Page', 'content': 'Actual page content', 'partial': False}
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text='<body>© 2026 Instagram from Meta</body>')))
    result = WebScraper(client=client, reader=Reader()).scrape('https://example.com/profile')
    assert result.scraper_used == 'jina' and result.text == 'Actual page content'


def test_instagram_uses_ytdlp_caption_and_marks_reel_partial(monkeypatch):
    import yt_dlp
    from brain_scrap.scrapers.instagram_scraper import InstagramScraper
    class YDL:
        def __init__(self, options): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def extract_info(self, url, download=False):
            return {'title': 'Reel', 'description': 'A real caption', 'uploader': 'Creator', 'formats': [{'ext': 'mp4'}]}
    monkeypatch.setattr(yt_dlp, 'YoutubeDL', YDL)
    source = InstagramScraper().scrape('https://www.instagram.com/reel/ABC123/')
    assert source.source_type == SourceType.instagram
    assert source.text == 'A real caption' and source.author == 'Creator'
    assert source.metadata['instagram_reel'] and source.metadata['fallback_partial']


def test_instagram_uses_jina_when_ytdlp_is_unavailable(monkeypatch):
    def no_embed(code):
        raise ValueError('No public embed')
    monkeypatch.setattr('brain_scrap.scrapers.instagram_scraper.read_post', no_embed)
    import yt_dlp
    from brain_scrap.scrapers.instagram_scraper import InstagramScraper
    class YDL:
        def __init__(self, options): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def extract_info(self, url, download=False): raise yt_dlp.utils.DownloadError('blocked')
    class Reader:
        def read(self, url):
            return {'title': 'Creator on Instagram: "A useful caption for the post"', 'description': '', 'content': ''}
    monkeypatch.setattr(yt_dlp, 'YoutubeDL', YDL)
    source = InstagramScraper(reader=Reader()).scrape('https://www.instagram.com/p/ABC123/')
    assert source.scraper_used == 'jina' and source.author == 'Creator'
    assert source.text == 'A useful caption for the post'


def test_instagram_optional_apify_actor_limits_results():
    from brain_scrap.scrapers.instagram_scraper import InstagramScraper
    class Apify:
        def run_actor(self, actor, args):
            assert actor == 'apify/instagram-scraper'
            assert args['resultsLimit'] == 1 and args['resultsType'] == 'reels'
            return [{'caption': 'Caption from actor', 'ownerUsername': 'creator'}]
    source = InstagramScraper(Apify(), ApifySettings(enabled=True, use_for_instagram=True)).scrape('https://instagram.com/reel/ABC/')
    assert source.scraper_used == 'apify' and source.author == 'creator'


def test_x_prefers_free_public_post_before_paid_actor():
    from brain_scrap.scrapers.x_scraper import XScraper
    class Apify:
        def run_actor(self, *args): pytest.fail('A successful public post should not start an actor')
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={'tweet': {'text': 'Public post'}})))
    result = XScraper(Apify(), client=client).scrape('https://x.com/user/status/123')
    assert result.text == 'Public post' and result.scraper_used == 'fxtwitter'


def test_youtube_alternate_captions_and_oembed_after_ytdlp_failure(monkeypatch):
    import yt_dlp
    from brain_scrap.scrapers import youtube_scraper
    class YDL:
        def __init__(self, options): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def extract_info(self, url, download=False): raise RuntimeError('yt-dlp unavailable')
    monkeypatch.setattr(yt_dlp, 'YoutubeDL', YDL)
    monkeypatch.setattr(youtube_scraper, '_alternate_captions', lambda ident, language: 'Alternative captions')
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={'title': 'Video', 'author_name': 'Author'})))
    source = youtube_scraper.YouTubeScraper(client=client).scrape('https://youtu.be/abc')
    assert source.title == 'Video' and source.author == 'Author'
    assert source.scraper_used == 'youtube-oembed'
    assert source.raw_transcript == 'Alternative captions'
    assert source.metadata['caption_provider'] == 'youtube-transcript-api'

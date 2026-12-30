from io import BytesIO
from unittest.mock import Mock

import httpx
from PIL import Image
import pytest

from brain_scrap.config import ApifySettings
from brain_scrap.scrapers.apify_client import ApifyError, ApifyClient
from brain_scrap.scrapers.x_archive import load_archive, post_id

URL = 'https://x.com/example_author/status/123456789/photo/2?s=20'
ROOT = '123456789'


def fixture_client(photos, count=128, text='Post'):
    buffer = BytesIO()
    Image.new('RGB', (5, 5)).save(buffer, 'JPEG')

    def handle(request):
        if request.url.host == 'api.fxtwitter.com':
            assert request.url.path == '/status/' + ROOT
            return httpx.Response(200, json={'tweet': {'id': ROOT, 'text': text, 'replies': count,
                'author': {'screen_name': 'Example_Author'}, 'media': {'photos': [{'url': p} for p in photos]}}})
        assert request.url.host == 'pbs.twimg.com' and request.url.params['name'] == 'orig'
        assert 'authorization' not in request.headers
        if 'redirect' in request.url.path:
            return httpx.Response(302, headers={'Location': 'http://localhost/'})
        return httpx.Response(200, content=b'not a photo' if 'bad' in request.url.path else buffer.getvalue())
    return httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True)


def reply(ident, text, handle='user', parent=ROOT, conv=ROOT):
    return {'id': str(ident), 'author': {'userName': handle}, 'inReplyToId': str(parent), 'text': text,
            'conversationId': conv, 'isReply': True, 'likeCount': 3}


def test_thread_comments_and_all_original_photos():
    client = fixture_client(['https://pbs.twimg.com/media/a.jpg?name=small',
                             'https://pbs.twimg.com/media/b?format=jpg&name=thumb'])
    actor = Mock()
    actor.run_actor.side_effect = [[
        reply(2, 'Second', 'example_author', 1), reply(1, 'First', 'example_author'),
        dict(reply(3, '@Example_Author How many ads?'), fullText='@Example_Author How'), reply(4, '3-5', 'example_author', 3),
        reply(5, 'Thank you!'), reply(6, 'Buy our amazing product?', 'spam', 222, '222'),
        reply(7, 'In which aspects?', 'another', 333),
        reply(ROOT, 'Original post')], [reply(5, 'Thank you!'), reply(8, 'Budget per country?')]]
    archive = load_archive(URL, ApifySettings(enabled=True), actor, client)
    assert archive.source.text == 'Post'
    assert list(archive.photos) == ['foto-1.jpg', 'foto-2.jpg']
    assert [r.id for r in archive.thread] == ['1', '2']
    assert [r.id for r in archive.comments] == ['3', '4', '8']
    assert archive.comments[0].text.endswith('How many ads?')
    assert archive.available == 7 and '128' in archive.warnings[0]
    assert sum(c.kwargs['max_charge_usd'] for c in actor.run_actor.call_args_list) == 0.08


def test_missing_or_unsafe_media_never_followed():
    client = fixture_client(['https://pbs.twimg.com.evil/media/unsafe.png', 'https://localhost/media/x.png',
                             'https://pbs.twimg.com/media/redirect.jpg', 'https://pbs.twimg.com/media/bad.jpg'])
    archive = load_archive(URL, ApifySettings(enabled=False), Mock(), client)
    assert not archive.photos and len(archive.warnings) == 5
    assert 'Apify' in archive.warnings[-1]


def test_no_replies_does_not_spend_credits_and_media_only_post_is_valid():
    actor = Mock()
    client = fixture_client(['https://pbs.twimg.com/media/a.jpg'], 0, '')
    archive = load_archive(URL.split('/photo')[0], ApifySettings(), actor, client)
    assert archive.photos and not archive.warnings
    actor.run_actor.assert_not_called()


def test_failed_replies_preserve_post():
    actor = Mock()
    actor.run_actor.side_effect = ApifyError('private detail')
    archive = load_archive(URL, ApifySettings(), actor, fixture_client([], 4))
    assert archive.source.text == 'Post' and not archive.comments
    assert len(archive.warnings) == 2 and 'private detail' not in str(archive.warnings)


@pytest.mark.parametrize('url', ['https://example.org/user/status/123', 'https://x.com/user',
                                'https://x.com/a/status/123/extra', 'https://x.com/abc/status/123/photo/9'])
def test_only_allow_x_status_links(url):
    with pytest.raises(ValueError):
        post_id(url)


def test_apify_limit_passed_to_run_only():
    def handle(request):
        if request.method == 'POST':
            assert request.url.params['maxTotalChargeUsd'] == '0.06'
            return httpx.Response(201, json={'data': {'status': 'SUCCEEDED', 'defaultDatasetId': 'd'}})
        assert 'maxTotalChargeUsd' not in request.url.params
        return httpx.Response(200, json=[])
    client = ApifyClient('token', client=httpx.Client(transport=httpx.MockTransport(handle)))
    assert client.run_actor('actor', {}, max_charge_usd=0.06) == []

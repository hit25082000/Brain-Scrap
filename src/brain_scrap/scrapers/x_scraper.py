import re
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from .base import ScraperProvider, URLClassifier
from .apify_client import ApifyError
from ..models import ScrapedSource
from ..config import ApifySettings


class IncompleteXArticleError(ValueError):
    pass


def _post_details(tweet):
    media = tweet.get('media')
    photos = media.get('photos') if isinstance(media, dict) else tweet.get('photos')
    if not photos:
        entities = tweet.get('extendedEntities')
        photos = entities.get('media') if isinstance(entities, dict) else tweet.get('mediaDetails')
    urls = []
    for photo in photos or []:
        if isinstance(photo, dict) and photo.get('type', 'photo') == 'photo':
            url = photo.get('media_url_https') or photo.get('url')
            if isinstance(url, str) and url not in urls:
                urls.append(url)
    author = tweet.get('author') or tweet.get('user') or {}
    handle = (author.get('screen_name') or author.get('userName')) if isinstance(author, dict) else None
    return urls, {'handle': handle, 'reply_count': tweet.get('replies', tweet.get('replyCount'))}


def _article_text(article):
    """Recover the text and embedded Markdown from an FxTwitter article."""
    content = article.get('content')
    if not isinstance(content, dict) or not isinstance(content.get('blocks'), list):
        return ''
    entities = content.get('entityMap') or []
    if isinstance(entities, list):
        entities = {str(item.get('key')): item.get('value', {}) for item in entities if isinstance(item, dict)}
    elif isinstance(entities, dict):
        entities = {str(key): value for key, value in entities.items()}
    else:
        entities = {}

    prefixes = {
        'header-one': '# ', 'header-two': '## ', 'header-three': '### ',
        'header-four': '#### ', 'header-five': '##### ', 'header-six': '###### ',
        'unordered-list-item': '- ', 'ordered-list-item': '1. ', 'blockquote': '> ',
    }
    parts = []
    has_text = False
    for block in content['blocks']:
        if not isinstance(block, dict):
            continue
        if block.get('type') == 'atomic':
            embedded = []
            for ref in block.get('entityRanges') or []:
                if not isinstance(ref, dict):
                    continue
                entity = entities.get(str(ref.get('key'))) or {}
                data = entity.get('data') if isinstance(entity, dict) else None
                markdown = data.get('markdown') if isinstance(data, dict) else None
                if isinstance(markdown, str) and markdown.strip():
                    embedded.append(markdown.strip())
                    has_text = True
            parts.append('\n\n'.join(embedded) if embedded else '[Embedded content unavailable]')
            continue
        text = block.get('text')
        if isinstance(text, str) and text.strip():
            parts.append(prefixes.get(block.get('type'), '') + text.strip())
            has_text = True
    return '\n\n'.join(parts) if has_text else ''


class XScraper(ScraperProvider):
    def __init__(self, apify=None, settings=None, client=None):
        self.apify, self.settings = apify, settings or ApifySettings()
        self.client = client or httpx.Client(timeout=15, follow_redirects=False)

    def _fxtwitter(self, url, kind, ident):
        canonical = 'https://x.com/i/status/' + ident
        try:
            response = self.client.get('https://api.fxtwitter.com/status/' + ident, headers={'User-Agent': 'Brain-Scrap/0.1'})
            response.raise_for_status()
            data = response.json()
            tweet = data.get('tweet') if isinstance(data, dict) else None
            if isinstance(tweet, dict) and str(tweet.get('id', ident)) == ident:
                photos, details = _post_details(tweet)
                post_text = tweet.get('text') if isinstance(tweet.get('text'), str) else ''
                article = tweet.get('article')
                title = None
                partial = kind.value != 'x_post'
                if isinstance(article, dict) and article:
                    body = _article_text(article)
                    if not body:
                        raise IncompleteXArticleError('X article detected, but its full text is unavailable')
                    partial = partial or '[Embedded content unavailable]' in body
                    title = article.get('title') if isinstance(article.get('title'), str) else None
                    post_text = '\n\n'.join(part for part in (post_text.strip(), title, body) if part)
                if post_text.strip() or photos:
                    author = tweet.get('author') or {}
                    author = (author.get('name') or author.get('screen_name')) if isinstance(author, dict) else None
                    return ScrapedSource(url=url, canonical_url=canonical, source_type=kind,
                        title=title or post_text[:120] or f'Post do X {ident}', author=author, text=post_text,
                        media_urls=photos, metadata={'fallback_partial': partial, **details}, scraper_used='fxtwitter')
        except IncompleteXArticleError:
            raise
        except (httpx.HTTPError, ValueError, TypeError):
            pass
        return None

    def scrape(self, url):
        kind = URLClassifier.classify(url)
        if not kind.value.startswith('x_'):
            raise ValueError('Not an X URL')
        match = re.search(r'/status/(\d+)', urlsplit(url).path)
        ident = match.group(1) if match else None
        fx_tried = False
        incomplete_article = None
        # Prefer the free public endpoint for a single post. Threads still try
        # the configured actor first because a single-post response is partial.
        if ident and kind.value == 'x_post' and self.settings.fallback_without_apify:
            fx_tried = True
            try:
                result = self._fxtwitter(url, kind, ident)
                if result:
                    return result
            except IncompleteXArticleError as exc:
                incomplete_article = exc
        apify_issue = None
        if self.apify and self.settings.enabled:
            try:
                items = self.apify.run_actor(self.settings.x_actor, {'startUrls': [url], 'maxItems': 100})
                if items:
                    texts = []
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        article = item.get('article') or {}
                        article_text = article.get('text') if isinstance(article, dict) else ''
                        text = item.get('fullText') or item.get('text') or article_text or ''
                        if isinstance(text, str) and text.strip():
                            texts.append(text.strip())
                    text = '\n\n'.join(texts)
                    if text:
                        first = next(item for item in items if isinstance(item, dict))
                        author = first.get('author') or {}
                        author = (author.get('userName') or author.get('name')) if isinstance(author, dict) else author
                        return ScrapedSource(url=url, canonical_url=url, source_type=kind, title=text[:120], author=author, text=text, metadata={'items': items}, scraper_used='apify')
                apify_issue = 'Apify returned no X content'
            except ApifyError as exc:
                if not self.settings.fallback_without_apify:
                    raise
                apify_issue = str(exc)
        if not self.settings.fallback_without_apify:
            raise ValueError(apify_issue or 'No X content')

        if not ident:
            raise ValueError('X fallback supports posts only')
        canonical = 'https://x.com/i/status/' + ident
        if not fx_tried:
            result = self._fxtwitter(url, kind, ident)
            if result:
                return result
        if incomplete_article:
            raise incomplete_article

        endpoints = [
            ('https://cdn.syndication.twimg.com/tweet-result', {'id': ident, 'lang': 'en'}),
            ('https://publish.x.com/oembed', {'url': canonical, 'omit_script': 'true'}),
        ]
        for endpoint, params in endpoints:
            try:
                response = self.client.get(endpoint, params=params)
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    continue
                text = data.get('text') or BeautifulSoup(data.get('html', ''), 'html.parser').get_text(' ', strip=True)
                photos, details = _post_details(data)
                if isinstance(text, str) and (text.strip() or photos):
                    user = data.get('user') or {}
                    author = user.get('name') if isinstance(user, dict) else None
                    return ScrapedSource(url=url, canonical_url=canonical, source_type=kind,
                        title=text[:120] or f'Post do X {ident}', author=author or data.get('author_name'),
                        text=text, media_urls=photos, metadata={'fallback_partial': True, **details}, scraper_used='x_fallback')
            except (httpx.HTTPError, ValueError, TypeError):
                continue
        detail = f' ({apify_issue}; public fallbacks unavailable)' if apify_issue else ''
        raise ValueError('Unable to retrieve X content' + detail)

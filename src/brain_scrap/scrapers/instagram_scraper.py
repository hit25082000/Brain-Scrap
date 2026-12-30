import re
from urllib.parse import urlsplit

import httpx

from .apify_client import ApifyError
from .base import ScraperProvider, URLClassifier, canonicalize_url, instagram_post_code
from .instagram_media import read_post
from .jina_reader import JinaReader, ReaderError
from ..config import ApifySettings
from ..models import ScrapedSource, SourceType


class InstagramScraper(ScraperProvider):
    def __init__(self, apify=None, settings=None, *, reader=None, use_jina=True, transcribe_reels=True):
        self.apify, self.settings = apify, settings or ApifySettings()
        self.reader, self.use_jina = reader or JinaReader(), use_jina
        self.transcribe_reels = transcribe_reels

    def _source(self, url, caption, title, author, method, reel):
        return ScrapedSource(
            url=url, canonical_url=canonicalize_url(url) if instagram_post_code(url) else url, source_type=SourceType.instagram,
            title=(title or caption.splitlines()[0] if caption else title) or 'Instagram',
            author=author, text=caption, scraper_used=method,
            # Captions alone do not represent images, carousels or a reel's audio.
            metadata={'instagram_reel': reel, 'fallback_partial': True},
        )

    def scrape(self, url):
        if URLClassifier.classify(url) != SourceType.instagram:
            raise ValueError('Not an Instagram post or reel URL')
        reel = bool(re.match(r'^/(?:reel|reels)/', urlsplit(url).path, re.I))
        code = instagram_post_code(url)
        if code:
            try:
                caption, author, photos, partial = read_post(code)
                title = caption.splitlines()[0][:120] if caption else f'Instagram · {code}'
                source = self._source(url, caption, title, author, 'instagram-embed', False)
                source.media_urls = photos
                source.metadata['fallback_partial'] = partial
                return source
            except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, IndexError):
                pass
        if self.apify and self.settings.enabled and self.settings.use_for_instagram:
            try:
                items = self.apify.run_actor(self.settings.instagram_actor, {
                    'directUrls': [url], 'resultsType': 'reels' if reel else 'posts', 'resultsLimit': 1,
                })
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    caption = item.get('caption') or item.get('description') or item.get('text') or ''
                    images = item.get('images')
                    if (code and item.get('shortCode') == code and isinstance(images, list)
                            and images and all(isinstance(image, str) for image in images)):
                        source = self._source(url, caption.strip() if isinstance(caption, str) else '', '',
                                              item.get('ownerFullName') or item.get('ownerUsername'), 'apify', False)
                        source.media_urls = images
                        source.metadata['fallback_partial'] = len(images) != len(item.get('childPosts') or images)
                        return source
                    if isinstance(caption, str) and caption.strip():
                        return self._source(url, caption.strip(), '', item.get('ownerFullName') or item.get('ownerUsername'), 'apify', reel)
            except ApifyError:
                if not self.settings.fallback_without_apify:
                    raise
            if not self.settings.fallback_without_apify:
                raise ValueError('Apify returned no Instagram content')

        import yt_dlp
        try:
            options = {'quiet': True, 'no_warnings': True, 'skip_download': True, 'noplaylist': True, 'socket_timeout': 15, 'retries': 0}
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=False)
            if isinstance(info, dict):
                caption = info.get('description')
                caption = caption.strip() if isinstance(caption, str) else ''
                if caption or (reel and self.transcribe_reels and info.get('formats')):
                    return self._source(url, caption, info.get('title'), info.get('uploader') or info.get('channel'), 'yt-dlp', reel)
        except (yt_dlp.utils.DownloadError, OSError, ValueError, TypeError, KeyError):
            pass

        if self.use_jina:
            try:
                data = self.reader.read(url)
                title = data['title'].strip()
                match = re.match(r'^(.*?)\s+(?:on|no|en)\s+Instagram:\s*["“](.*)["”]\s*$', title, re.I | re.S)
                author = match.group(1).strip() if match else None
                caption = match.group(2).strip() if match else data['description'].strip()
                generic = ('instagram photos and videos', 'log in to instagram', 'sign up for instagram')
                if caption and len(caption) >= 20 and not any(phrase in caption.lower() for phrase in generic):
                    return self._source(url, caption, caption.splitlines()[0][:120], author, 'jina', reel)
            except ReaderError:
                pass
        raise ValueError('Could not retrieve Instagram content; try capturing the open browser tab')

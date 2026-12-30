import html
import json
import logging
import re
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urlsplit

from .base import ScraperProvider, URLClassifier
from .apify_client import ApifyError
from ..models import ScrapedSource, SourceType
from ..config import ApifySettings

logger = logging.getLogger(__name__)


def _alternate_captions(video_id, language='auto'):
    """Try public captions through an independent client, with bounded requests."""
    from requests import Session
    from youtube_transcript_api import YouTubeTranscriptApi

    class TimeoutSession(Session):
        def request(self, method, url, **kwargs):
            if kwargs.get('timeout') is None:
                kwargs['timeout'] = 15
            return super().request(method, url, **kwargs)

    with TimeoutSession() as session:
        api = YouTubeTranscriptApi(http_client=session)
        if language == 'auto':
            tracks = api.list(video_id)
            available = list(tracks)
            # With multiple tracks the first one need not match the audio.
            track = available[0] if len(available) == 1 else None
            segments = track.fetch() if track else []
        else:
            segments = api.fetch(video_id, languages=[language])
        return ' '.join(segment.text.strip() for segment in segments if segment.text.strip())


def _caption_text(data, ext):
    if ext == 'json3':
        obj = json.loads(data)
        lines = [''.join(s.get('utf8', '') for s in e.get('segs', [])) for e in obj.get('events', [])]
    elif ext == 'srv1':
        lines = [''.join(node.itertext()) for node in ET.fromstring(data).iter('text')]
    else:
        lines = []
        for line in data.splitlines():
            line = line.strip()
            if not line or line.startswith(('WEBVTT', 'NOTE', 'Kind:', 'Language:')) or '-->' in line or line.isdigit():
                continue
            lines.append(re.sub(r'<[^>]*>', '', line))
    result = []
    for line in lines:
        line = ' '.join(html.unescape(line).split())
        if line and (not result or line != result[-1]):
            result.append(line)
    return ' '.join(result)


class YouTubeScraper(ScraperProvider):
    def __init__(self, apify=None, settings=None, *, language='auto', fetch_captions=True, client=None, captions_only=False):
        self.apify, self.settings = apify, settings or ApifySettings()
        self.language, self.fetch_captions = language, fetch_captions
        self.client = client
        self.captions_only = captions_only
    def scrape(self, url):
        if URLClassifier.classify(url) != SourceType.youtube: raise ValueError('Not a YouTube URL')
        p = urlsplit(url); video_id = (parse_qs(p.query).get('v') or [p.path.rstrip('/').split('/')[-1]])[0]
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', video_id): raise ValueError('Invalid video ID')
        canonical = 'https://www.youtube.com/watch?v=' + video_id
        item = None
        if self.apify and self.settings.enabled and self.settings.use_for_youtube:
            try:
                items = self.apify.run_actor(self.settings.youtube_actor, {'startUrls': [{'url': canonical}], 'maxResults': 1})
                if items:
                    item = items[0]
                    if item.get('transcript'):
                        return ScrapedSource(url=url, canonical_url=canonical, source_type=SourceType.youtube, title=item.get('title') or video_id, author=item.get('channelName') or item.get('channelTitle'), text=item.get('text') or item.get('description') or '', raw_transcript=item['transcript'], metadata=item, scraper_used='apify')
            except ApifyError:
                if not self.settings.fallback_without_apify: raise
        if self.settings.use_for_youtube and self.settings.enabled and not self.settings.fallback_without_apify:
            if item:
                return ScrapedSource(url=url, canonical_url=canonical, source_type=SourceType.youtube, title=item.get('title') or video_id, author=item.get('channelName') or item.get('channelTitle'), text=item.get('text') or item.get('description') or '', metadata=item, scraper_used='apify')
            raise ValueError('No YouTube content')
        import yt_dlp
        from yt_dlp.networking.exceptions import HTTPError, RequestError
        info, transcript, yt_error, metadata_provider = {}, None, None, None
        options = {'quiet': True, 'skip_download': True, 'noplaylist': True}
        if self.captions_only:
            options.update(socket_timeout=8, retries=0, extractor_retries=0, no_warnings=True)
        with yt_dlp.YoutubeDL(options) as ydl:
            try:
                info = ydl.extract_info(canonical, download=False)
                info = info if isinstance(info, dict) else {}
                if info:
                    metadata_provider = 'yt-dlp'
                rate_limited = False
                groups = [info.get(group) or {} for group in ('subtitles', 'automatic_captions')]
                languages = {key for group in groups for key in group}
                original = [key for key in languages if key.lower().endswith('-orig')]
                source_language = info.get('language')
                if self.language != 'auto':
                    wanted = self.language
                elif original:
                    wanted = original[0].rsplit('-', 1)[0]
                elif source_language:
                    wanted = source_language
                elif len(languages) == 1:
                    wanted = next(iter(languages))
                else:
                    wanted = None
                for group in (('subtitles', 'automatic_captions') if self.fetch_captions else ()):
                    caption_groups = info.get(group) or {}
                    for track_language, tracks in caption_groups.items():
                        if not wanted or track_language.lower().split('-')[0] != wanted.lower().split('-')[0]:
                            continue
                        for track in tracks:
                            ext = track.get('ext')
                            if ext not in ('vtt', 'json3', 'srv1') or not track.get('url'): continue
                            try:
                                with ydl.urlopen(track['url']) as response:
                                    transcript = _caption_text(response.read().decode('utf-8-sig'), ext)
                                if transcript: break
                            except HTTPError as exc:
                                if exc.status == 429:
                                    rate_limited = True
                                    break
                                continue
                            except (RequestError, ValueError, KeyError, UnicodeError, ET.ParseError, OSError):
                                continue
                        if transcript or rate_limited: break
                    if transcript or rate_limited: break
            except Exception as exc:
                yt_error = exc
                info, transcript = {}, None
        caption_provider = None
        if not transcript and self.fetch_captions:
            try:
                transcript = _alternate_captions(video_id, self.language) or None
                if transcript:
                    caption_provider = 'youtube-transcript-api'
            except Exception as exc:
                # This is an optional provider; report only the error type and
                # continue to the configured audio transcription fallback.
                logger.info('Alternate YouTube captions unavailable: %s', type(exc).__name__)
        if self.captions_only:
            return ScrapedSource(url=url, canonical_url=canonical, source_type=SourceType.youtube,
                                 title=info.get('title') or video_id, raw_transcript=transcript,
                                 metadata={'caption_provider': caption_provider}, scraper_used='yt-dlp')
        if not info and not item:
            try:
                import httpx
                client = self.client or httpx.Client(timeout=10, follow_redirects=False, trust_env=False)
                response = client.get('https://www.youtube.com/oembed', params={'url': canonical, 'format': 'json'})
                response.raise_for_status()
                data = response.json()
                if isinstance(data, dict) and (data.get('title') or data.get('author_name')):
                    info = {'title': data.get('title'), 'uploader': data.get('author_name')}
                    metadata_provider = 'youtube-oembed'
            except (httpx.HTTPError, ValueError, TypeError):
                pass
        if not info and not item and not transcript:
            if yt_error:
                raise yt_error
            raise ValueError('Unable to retrieve YouTube metadata or captions')
        scraper_used = 'apify+yt-dlp' if item and metadata_provider == 'yt-dlp' else 'apify' if item else metadata_provider or caption_provider or 'yt-dlp'
        return ScrapedSource(url=url, canonical_url=canonical, source_type=SourceType.youtube, title=(item or {}).get('title') or info.get('title') or video_id, author=(item or {}).get('channelName') or (item or {}).get('channelTitle') or info.get('channel') or info.get('uploader'), text=(item or {}).get('text') or (item or {}).get('description') or info.get('description') or '', raw_transcript=transcript, metadata={'subtitles': info.get('subtitles', {}), 'automatic_captions': info.get('automatic_captions', {}), 'duration': info.get('duration'), 'caption_provider': caption_provider}, scraper_used=scraper_used)

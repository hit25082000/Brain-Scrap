"""Transcript retrieval independent of the note formatter and capture queue."""
import html
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

import yaml

from ..models import JobStatus, ScrapedSource, SourceType, TranscriptResult
from ..scrapers.base import URLClassifier
from ..scrapers.youtube_scraper import YouTubeScraper


def video_source(url: str) -> ScrapedSource:
    """Only pass a public video ID to downloaders, never tracking or share tokens."""
    url = url.strip()
    kind = URLClassifier.classify(url)
    parts = urlsplit(url)
    path = parts.path.rstrip('/')
    if kind == SourceType.youtube:
        if path == '/watch' and not parts.hostname.rstrip('.').endswith('youtu.be'):
            video_id = parse_qs(parts.query).get('v', [''])[0]
        elif parts.hostname.rstrip('.').endswith('youtu.be') and path.count('/') == 1:
            video_id = path[1:]
        elif re.fullmatch(r'/(shorts|live)/[^/]+', path):
            video_id = path.split('/')[-1]
        else:
            raise ValueError('Invalid video')
        canonical = 'https://www.youtube.com/watch?v=' + video_id
    elif kind == SourceType.instagram and re.fullmatch(r'/reels?/[^/]+', path):
        video_id = path.split('/')[-1]
        canonical = f'https://www.instagram.com/reel/{video_id}/'
    else:
        raise ValueError('Unsupported video')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', video_id):
        raise ValueError('Invalid video ID')
    return ScrapedSource(url=canonical, canonical_url=canonical, source_type=kind, title=video_id)


def job_transcript(job, settings) -> TranscriptResult | None:
    """Only read a confirmed transcript from the specific note saved for this capture."""
    if (not job or job.status != JobStatus.completed or job.storage_id != 'obsidian'
            or not job.saved_path or not job.transcription_used or job.trigger == 'extension-page'
            or job.source_type not in (SourceType.youtube, SourceType.instagram, SourceType.file)):
        return None
    try:
        vault = Path(settings.obsidian.vault_path).resolve(strict=True)
        path = Path(job.saved_path).resolve(strict=True)
        if (not path.is_relative_to(vault) or path.suffix.lower() != '.md'
                or not path.is_file() or path.stat().st_size > 10_000_000):
            return None
        note = path.read_text(encoding='utf-8-sig')
        front, separator, body = note.partition('\n---\n')
        if not separator or not front.startswith('---\n'):
            return None
        meta = yaml.safe_load(front[4:])
        if not isinstance(meta, dict) or meta.get('source_type') != job.source_type:
            return None
        link = meta.get('canonical_url') or meta.get('url')
        if not isinstance(link, str):
            return None
        if job.source_type == SourceType.file:
            if Path(job.url).resolve().as_uri() != link:
                return None
        elif video_source(link).url != video_source(job.url).url:
            return None
        _, marker, raw = body.rpartition('<details>')
        if not marker:
            return None
        opening = re.match(r'\s*<summary>(?:Raw content / transcript|Conteúdo original / transcrição)'
                           r'</summary>\s*<pre(?: style="[^"]*")?>', raw)
        if not opening:
            return None
        text, end, _ = raw[opening.end():].partition('</pre>\n</details>')
        if not end:
            return None
        if job.source_type == SourceType.instagram:
            text = text.partition('## Transcrição do áudio\n')[2]
        if text.strip():
            return TranscriptResult(text=html.unescape(text).strip(), source='obsidian',
                                    provider_used=job.transcription_used)
    except (ValueError, OSError, RuntimeError, yaml.YAMLError):
        return None
    return None


def saved_transcript(job_store, settings, source) -> TranscriptResult | None:
    # A Short, a watch link and a share URL can refer to the same video.
    for job in job_store.list_jobs(limit=-1, status=JobStatus.completed):
        if job.source_type != source.source_type or not job.transcription_used:
            continue
        try:
            if video_source(job.url).url != source.url:
                continue
        except ValueError:
            continue
        result = job_transcript(job, settings)
        if result:
            return result
    return None


def youtube_captions(source, language: str) -> TranscriptResult | None:
    # Public subtitles only. No Apify actor, formatter, or automatic audio fallback.
    result = YouTubeScraper(language=language, captions_only=True).scrape(source.url)
    if result.raw_transcript and result.raw_transcript.strip():
        return TranscriptResult(text=result.raw_transcript.strip(), source='captions',
                                provider_used=result.metadata.get('caption_provider') or 'yt-dlp')
    return None


def subtitle_text(path: Path) -> TranscriptResult:
    """Read timestamped SRT/VTT cues, leaving numeric speech and repeated words intact."""
    data = path.read_bytes()
    try:
        contents = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        contents = data.decode('cp1252')
    lines = []
    in_cue = False
    for line in contents.splitlines():
        line = line.strip()
        if not line:
            in_cue = False
        elif re.match(r'^(?:\d+:)?\d{2}:\d{2}[.,]\d+\s+-->\s+\d', line):
            in_cue = True
        elif in_cue:
            text = html.unescape(re.sub(r'<[^<>]*>', '', line)).strip()
            if text:
                lines.append(text)
    return TranscriptResult(text='\n'.join(lines), source='subtitle_file', provider_used=path.suffix[1:])

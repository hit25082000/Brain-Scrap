"""Explicit X archive. Only public post IDs go to the reply collectors."""
from dataclasses import dataclass, field
from io import BytesIO
import re
from urllib.parse import urlsplit

import httpx
from PIL import Image

from ..models import ScrapedSource, SourceType
from .apify_client import ApifyError
from .base import URLClassifier
from .x_scraper import XScraper, _post_details


def post_id(url):
    match = re.fullmatch(r'/(?:\w+/|i/web/)?status/([0-9]{1,20})(?:/photo/[1-4])?/?', urlsplit(url).path, re.ASCII)
    if not match or URLClassifier.classify(url) not in (SourceType.x_post, SourceType.x_thread):
        raise ValueError('Use o link público de um post ou foto do X.')
    return match[1]


def _handle(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_]{1,15}', value) else ''


def _text(row):
    # Some long posts have a truncated legacy fullText despite its name.
    return max((s.strip() for s in (row.get('text'), row.get('fullText')) if isinstance(s, str)),
               key=len, default='')


@dataclass
class Reply:
    id: str
    parent: str
    handle: str
    text: str
    likes: int


@dataclass
class Archive:
    ident: str
    source: ScrapedSource
    handle: str
    photos: dict[str, bytes] = field(default_factory=dict)
    thread: list[Reply] = field(default_factory=list)
    comments: list[Reply] = field(default_factory=list)
    available: int = 0
    warnings: list[str] = field(default_factory=list)


def _photo(client, url):
    # Reconstruct the CDN URL. Never follow a provider-supplied redirect or filesystem name.
    match = re.fullmatch(r'https://pbs\.twimg\.com/media/([a-zA-Z0-9_-]{1,100})(?:\.(jpg|jpeg|png|webp))?(?:\?[^#]*)?', url)
    if not match:
        raise ValueError('Invalid photo URL')
    fmt = match[2] or httpx.URL(url).params.get('format')
    if fmt not in ('jpg', 'jpeg', 'png', 'webp'):
        raise ValueError('Invalid photo format')
    address = f'https://pbs.twimg.com/media/{match[1]}.{fmt}?name=orig'
    with client.stream('GET', address, follow_redirects=False) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes(65536):
            if len(data) + len(chunk) > 12 * 1024 * 1024:
                raise ValueError('Photo too large')
            data.extend(chunk)
    with Image.open(BytesIO(data), formats=['JPEG', 'PNG', 'WEBP']) as image:
        if image.width * image.height > 40_000_000:
            raise ValueError('Photo too large')
        ext = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp'}[image.format]
        image.load()
    return ext, bytes(data)


def _replies(rows, root):
    replies = {}
    for row in rows:
        if not isinstance(row, dict) or row.get('isRetweet') or row.get('isReply') is False:
            continue
        ident, parent = str(row.get('id')), str(row.get('inReplyToId'))
        if ident == root or (parent != root and str(row.get('conversationId')) != root):
            continue
        if not all(re.fullmatch('[0-9]{1,20}', v) for v in (ident, parent)):
            continue
        author = row.get('author')
        handle = _handle(author.get('userName')) if isinstance(author, dict) else ''
        text = _text(row)
        if not handle or not text:
            continue
        likes = row.get('likeCount')
        replies[ident] = Reply(ident, parent, handle, text, likes if isinstance(likes, int) else 0)
    return replies


def _select(archive, replies):
    archive.available = len(replies)
    by_author = {r.id for r in replies.values() if r.handle.casefold() == archive.handle.casefold()}
    chain = {archive.ident}
    answered = {}
    candidates = []
    seen = set()
    for r in sorted(replies.values(), key=lambda r: int(r.id)):
        if r.id in by_author:
            if r.parent in chain:
                archive.thread.append(r)
                chain.add(r.id)
            else:
                answered.setdefault(r.parent, []).append(r)
    for r in replies.values():
        if r.id in by_author:
            continue
        body = re.sub(r'https?://\S+|@\w+', '', r.text).strip().casefold()
        words = re.findall(r'\w+', body)
        question = '?' in body and len(words) >= 3
        appreciation = re.match(r'^(thanks?\b|thank you\b|obrigad[oa]\b|valeu\b|gracias\b)', body)
        if r.parent not in chain and r.id not in answered and len(words) < 12:
            continue
        if r.id not in answered and not question and (len(words) < 12 or (appreciation and len(words) < 25)):
            continue
        score = (r.id in answered, question, r.likes, min(len(words), 80))
        candidates.append((score, body, r))
    for _, body, r in sorted(candidates, key=lambda item: item[0], reverse=True):
        if body in seen:
            continue
        seen.add(body)
        archive.comments.append(r)
        archive.comments.extend(answered.get(r.id, []))
        if len(seen) == 10:
            break
    # Keep author replies even if their parent was outside the sample.
    included = {r.id for r in archive.comments}
    for group in answered.values():
        archive.comments.extend(r for r in group if r.id not in included)


def load_archive(url, settings, apify, client):
    ident = post_id(url)
    canonical = 'https://x.com/i/status/' + ident
    source = None
    if settings.fallback_without_apify:
        try:
            source = XScraper(client=client).scrape(canonical)
        except ValueError:
            pass
    if not settings.enabled:
        apify = None
    if source is None and apify:
        try:
            rows = apify.run_actor(settings.x_actor, {'startUrls': [canonical], 'maxItems': 1}, max_charge_usd=0.02)
        except ApifyError:
            rows = []
        for row in rows:
            if not isinstance(row, dict) or str(row.get('id')) != ident:
                continue
            photos, details = _post_details(row)
            text = _text(row)
            if text or photos:
                source = ScrapedSource(url=url, canonical_url=canonical, source_type=SourceType.x_post,
                    title=text[:120], text=text, media_urls=photos, metadata=details, scraper_used='apify')
                break
    if source is None:
        raise ValueError('Não foi possível ler o post público do X. Confira o link e os provedores.')
    archive = Archive(ident, source, _handle(source.metadata.get('handle')))
    if source.metadata.get('fallback_partial'):
        archive.warnings.append('O provedor retornou uma versão parcial do post.')
    for index, photo in enumerate(source.media_urls[:4], 1):
        try:
            ext, data = _photo(client, photo)
            archive.photos[f'foto-{index}.{ext}'] = data
        except (httpx.HTTPError, ValueError, OSError, Image.DecompressionBombError, SyntaxError):
            archive.warnings.append(f'Foto {index} indisponível ou fora dos limites.')
    requested = re.search(r'/photo/([1-4])', urlsplit(url).path)
    if requested and int(requested[1]) > len(source.media_urls):
        archive.warnings.append('A foto indicada no link não veio na resposta do provedor.')
    count = source.metadata.get('reply_count')
    if count == 0:
        return archive
    if not apify:
        archive.warnings.append('Comentários indisponíveis. Ative o Apify e configure a chave para coletá-los.')
        return archive
    try:
        rows = apify.run_actor('apidojo/twitter-replies-scraper', {'tweetIds': [ident], 'maxItems': 100},
                               max_charge_usd=0.06)
    except ApifyError:
        rows = []
    replies = _replies(rows, ident)
    # The replies feed can be almost entirely the author's thread. Supplement it
    # with ranked search only for larger conversations on the supported actor.
    others = sum(r.handle.casefold() != archive.handle.casefold() for r in replies.values())
    if (others < 5 and isinstance(count, int) and count >= 50 and settings.x_actor == 'apidojo/tweet-scraper'
            and source.scraper_used != 'apify'):
        try:
            top = apify.run_actor(settings.x_actor, {'searchTerms': ['conversation_id:' + ident],
                                  'sort': 'Top', 'maxItems': 50}, max_charge_usd=0.02)
            replies.update(_replies(top, ident))
        except ApifyError:
            archive.warnings.append('A busca complementar de comentários falhou.')
    _select(archive, replies)
    if not replies:
        archive.warnings.append('O Apify não retornou respostas verificáveis para este post.')
    elif isinstance(count, int) and len(replies) < count:
        archive.warnings.append(f'Amostra parcial de {len(replies)} respostas. O post indicava {count} na captura.')
    return archive

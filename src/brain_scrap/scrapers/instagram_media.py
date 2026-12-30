"""Read the public post embed without browser credentials or executable scripts."""
from io import BytesIO
import json
import re
from urllib.parse import urlsplit

import httpx
from PIL import Image

from .base import URLClassifier


def _read(client, url, limit):
    URLClassifier.validate(url, resolve=True)
    with client.stream('GET', url, follow_redirects=False) as response:
        response.raise_for_status()
        data = bytearray()
        for block in response.iter_bytes(65536):
            if len(data) + len(block) > limit:
                raise ValueError('Instagram response too large')
            data.extend(block)
        return bytes(data)


def _media(html, code):
    # Instagram embeds a JSON string inside the script's contextJSON property.
    for match in re.finditer(r'"contextJSON"\s*:\s*', html):
        try:
            raw, _ = json.JSONDecoder().raw_decode(html, match.end())
            media = json.loads(raw)['gql_data']['shortcode_media']
            if media['shortcode'] == code:
                return media
        except (KeyError, TypeError, ValueError, RecursionError):
            continue
    raise ValueError('Instagram post unavailable')


def read_post(code):
    url = f'https://www.instagram.com/p/{code}/embed/captioned/'
    with httpx.Client(timeout=12, trust_env=False) as client:
        media = _media(_read(client, url, 4_000_000).decode(), code)
    sidecar = media.get('edge_sidecar_to_children')
    if sidecar:
        edges = sidecar['edges']
        if not edges or len(edges) != sidecar.get('count', len(edges)):
            raise ValueError('Incomplete Instagram carousel')
        nodes = [edge['node'] for edge in edges]
    elif media.get('__typename') == 'GraphImage':
        nodes = [media]
    else:
        # The parent display_url on a sidecar is only its cover.
        raise ValueError('No Instagram photos')
    photos = [node['display_url'] for node in nodes if not node.get('is_video')]
    if not photos or not all(isinstance(photo, str) and photo for photo in photos):
        raise ValueError('Missing Instagram images')
    captions = (media.get('edge_media_to_caption') or {}).get('edges') or []
    caption = captions[0]['node']['text'].strip() if captions else ''
    owner = media.get('owner') or {}
    return caption, owner.get('full_name') or owner.get('username'), photos, len(photos) != len(nodes)


def download_photos(urls):
    """Download in slide order. Return only a complete set of verified image files."""
    if not 1 <= len(urls) <= 20:
        raise ValueError('Invalid Instagram photo count')
    photos = []
    remaining = 80_000_000
    with httpx.Client(timeout=15, trust_env=False) as client:
        for url in urls:
            parts = urlsplit(url)
            if (parts.scheme != 'https' or parts.port not in (None, 443)
                    or not (parts.hostname or '').endswith(('.cdninstagram.com', '.fbcdn.net'))):
                raise ValueError('Invalid Instagram image host')
            data = _read(client, url, min(remaining, 16_000_000))
            remaining -= len(data)
            with Image.open(BytesIO(data), formats=['JPEG', 'PNG', 'WEBP']) as image:
                if image.width * image.height > 25_000_000:
                    raise ValueError('Instagram image too large')
                image.load()
                extension = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp'}[image.format]
            photos.append((extension, data))
    return photos

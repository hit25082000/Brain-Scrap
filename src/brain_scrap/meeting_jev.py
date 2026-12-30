"""Experimental TypeSafe image decision for an explicitly approved meeting crop.

The caller owns consent and must bind the approval to the meeting and image
digests shown in the preview. This module never creates or modifies images.
"""
import hashlib
import hmac
import io
import json
import uuid
from dataclasses import dataclass

import httpx
from PIL import Image, UnidentifiedImageError


@dataclass(frozen=True)
class ImageApproval:
    session_id: str
    sha256: tuple[str, ...]


@dataclass(frozen=True)
class SpeakerSuggestion:
    candidate: str | None
    reason: str


def _validate_image(data: bytes) -> str:
    if not data or len(data) > 16 * 1024 * 1024:
        raise ValueError('Invalid image size')
    try:
        with Image.open(io.BytesIO(data)) as image:
            fmt = image.format
            width, height = image.size
            if fmt not in ('PNG', 'JPEG') or getattr(image, 'n_frames', 1) != 1:
                raise ValueError('Only still PNG or JPEG images are supported')
            if not (280 <= width <= 1568 and 280 <= height <= 1568):
                raise ValueError('Image dimensions must be between 280 and 1568 pixels')
            image.verify()
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError('Invalid image') from exc
    return 'image/png' if fmt == 'PNG' else 'image/jpeg'


def suggest_speaker(session_id: str, images: list[bytes], candidates: list[str],
                    approval: ImageApproval, api_key: str, *, client=None,
                    model: str = 'jev-1.14.0') -> SpeakerSuggestion:
    """Return a suggestion, or inconclusive on service errors.

    Invalid approval and input raise ValueError before any network request.
    Approved image bytes and candidates must come from trusted server-side
    session state, never directly from an unauthenticated client.
    """
    if not session_id or approval.session_id != session_id:
        raise ValueError('Approval does not match the session')
    if not 1 <= len(images) <= 4 or len(images) != len(approval.sha256):
        raise ValueError('Approval does not match the selected images')
    if not 1 <= len(candidates) <= 254 or len(set(candidates)) != len(candidates):
        raise ValueError('Invalid candidates')
    if any(not isinstance(name, str) or not name.strip() or len(name) > 200 for name in candidates):
        raise ValueError('Invalid candidate name')
    if sum(map(len, images)) > 24 * 1024 * 1024:
        raise ValueError('Images exceed request size limit')
    formats = []
    for data, expected in zip(images, approval.sha256):
        actual = hashlib.sha256(data).hexdigest()
        if not isinstance(expected, str) or not hmac.compare_digest(actual, expected):
            raise ValueError('Image differs from approved preview')
        formats.append(_validate_image(data))
    if not api_key:
        return SpeakerSuggestion(None, 'missing_key')

    refs = [str(uuid.uuid4()) for _ in images]
    criteria = {f'candidate_{index}': name for index, name in enumerate(candidates)}
    criteria['inconclusive'] = 'The indicator is absent, ambiguous, conflicting, or does not identify any candidate.'
    request = {
        'model': model,
        'state': {'frames': refs},
        'assets': {ref: {'type': 'image', 'part': f'image_{i}'} for i, ref in enumerate(refs)},
        'questions': {'speaker': {'type': 'choice',
            'instructions': 'Which candidate has the active speaking indicator in the frames? Choose inconclusive if uncertain. Do not identify people by appearance.',
            'criteria': criteria}},
    }
    files = [('request', (None, json.dumps(request, ensure_ascii=False), 'application/json'))]
    files.extend((f'image_{i}', (f'crop_{i}', data, formats[i])) for i, data in enumerate(images))
    headers = {'Authorization': 'Bearer ' + api_key, 'TypeSafe-Danger-Zone-Images': 'true'}
    own_client = client is None
    client = client or httpx.Client(timeout=10.0)
    try:
        response = client.post('https://api.typesafe.ai/v1/systemone', headers=headers, files=files, timeout=10.0)
        if response.status_code in (401, 403):
            return SpeakerSuggestion(None, 'invalid_key')
        response.raise_for_status()
        answer = response.json()['answers']['speaker']
        choice = answer['choice']
        if answer.get('type') != 'choice' or choice not in criteria:
            return SpeakerSuggestion(None, 'invalid_response')
        if choice == 'inconclusive':
            return SpeakerSuggestion(None, 'inconclusive')
        return SpeakerSuggestion(candidates[int(choice.removeprefix('candidate_'))], 'suggestion')
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
        return SpeakerSuggestion(None, 'unavailable')
    finally:
        if own_client:
            client.close()

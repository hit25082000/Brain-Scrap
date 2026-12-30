import hashlib
import io
import json

import httpx
import pytest
from PIL import Image

from brain_scrap.meeting_jev import ImageApproval, suggest_speaker


def image_bytes():
    out = io.BytesIO()
    Image.new('RGB', (280, 280), 'white').save(out, format='PNG')
    return out.getvalue()


def test_sends_only_approved_images_and_returns_allowed_suggestion():
    image = image_bytes()
    seen = []

    def handler(request):
        seen.append(request)
        assert request.headers['typesafe-danger-zone-images'] == 'true'
        assert image in request.content
        assert b'private transcript' not in request.content
        return httpx.Response(200, json={'answers': {'speaker': {'type': 'choice', 'choice': 'candidate_1'}}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = suggest_speaker('meeting-1', [image], ['Ana', 'Bia'],
                                 ImageApproval('meeting-1', (hashlib.sha256(image).hexdigest(),)), 'key', client=client)
    assert result.candidate == 'Bia'
    assert len(seen) == 1


@pytest.mark.parametrize('session,digest', [('other', 'correct'), ('meeting-1', 'wrong')])
def test_rejects_changed_session_or_image_before_network(session, digest):
    image = image_bytes()
    value = hashlib.sha256(image).hexdigest() if digest == 'correct' else '0' * 64
    def fail(request):
        pytest.fail('No request should be made')
    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(ValueError):
            suggest_speaker('meeting-1', [image], ['Ana'], ImageApproval(session, (value,)), 'key', client=client)


@pytest.mark.parametrize('status,answer', [(200, 'inconclusive'), (200, 'unknown'), (429, 'candidate_0')])
def test_failures_and_inconclusive_do_not_assign_a_speaker(status, answer):
    image = image_bytes()
    approval = ImageApproval('meeting-1', (hashlib.sha256(image).hexdigest(),))
    def handler(request):
        return httpx.Response(status, json={'answers': {'speaker': {'type': 'choice', 'choice': answer}}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert suggest_speaker('meeting-1', [image], ['Ana'], approval, 'key', client=client).candidate is None

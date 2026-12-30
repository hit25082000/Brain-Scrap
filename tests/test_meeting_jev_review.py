import io
import base64

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from brain_scrap.meeting_jev import SpeakerSuggestion
from brain_scrap.meeting_jev_review import MeetingJevReviews


def test_review_requires_preview_origin_and_single_use():
    calls = []
    def decide(session, images, candidates, approval, key):
        calls.append((session, images, candidates, approval, key))
        return SpeakerSuggestion('Ana', 'suggestion')

    image = io.BytesIO()
    Image.new('RGB', (280, 280)).save(image, format='PNG')
    reviews = MeetingJevReviews(lambda: 'key', decision=decide)
    path = reviews.register('session', [image.getvalue()], ['Ana', '<Bia>'])
    app = FastAPI()
    app.include_router(reviews.router())
    client = TestClient(app)
    confirm = path + '/confirm'

    assert client.post(confirm, headers={'Origin': 'http://testserver'}, json={'confirmed': True}).status_code == 403
    page = client.get(path)
    assert page.status_code == 200
    assert '&lt;Bia&gt;' in page.text
    assert client.post(confirm, headers={'Origin': 'https://other.example'}, json={'confirmed': True}).status_code == 403
    assert client.post(confirm, headers={'Origin': 'http://testserver'}, json={'confirmed': False}).status_code == 400
    response = client.post(confirm, headers={'Origin': 'http://testserver'}, json={'confirmed': True})
    assert response.json()['candidate'] == 'Ana'
    assert calls[0][1] == [image.getvalue()]
    assert calls[0][3].session_id == 'session'
    assert client.post(confirm, headers={'Origin': 'http://testserver'}, json={'confirmed': True}).status_code == 404
    assert len(calls) == 1


def test_evidence_requires_an_existing_meeting_and_creates_a_preview(tmp_path, monkeypatch):
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_DIR', str(tmp_path))
    session = 'c23c4523-f236-4ca3-b0b8-6eb223f52018'
    image = io.BytesIO()
    Image.new('RGB', (280, 280)).save(image, format='PNG')
    payload = {'session_id': session, 'image_base64': base64.b64encode(image.getvalue()).decode(),
               'candidates': ['Ana'], 'timestamp': 13.2}
    reviews = MeetingJevReviews()
    app = FastAPI()
    app.include_router(reviews.router())
    client = TestClient(app)
    headers = {'Origin': 'chrome-extension://' + 'a' * 32}
    assert client.post('/api/meeting-jev/evidence', json=payload).status_code == 403
    assert client.post('/api/meeting-jev/evidence', headers=headers, json=payload).status_code == 404
    folder = tmp_path / 'meetings' / session
    folder.mkdir(parents=True)
    (folder / 'meeting.json').write_text('{}', encoding='utf-8')
    response = client.post('/api/meeting-jev/evidence', headers=headers, json=payload)
    assert response.status_code == 200
    preview = client.get(response.json()['review_url'])
    assert '13.2 s' in preview.text
    assert base64.b64encode(image.getvalue()).decode() in preview.text

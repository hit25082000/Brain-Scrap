import time
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient

from brain_scrap.config import AppSettings
from brain_scrap.meeting_server import meeting_router


def test_upload_review_and_save_are_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_DIR', str(tmp_path / 'data'))
    from brain_scrap.meeting import openai_transcribe as transcribe
    monkeypatch.setattr(transcribe, 'transcribe_meeting', lambda *args, **kwargs: [
        {'start': 1.0, 'end': 2.0, 'speaker': 'Participante 1', 'text': 'Olá', 'source': 'tab'}
    ])
    vault = tmp_path / 'vault'
    vault.mkdir()
    settings = AppSettings()
    settings.obsidian.vault_path = str(vault)

    class Store:
        def load(self):
            return settings

    class Secrets:
        def get_secret(self, name):
            return 'test-key'

    app = FastAPI()
    app.include_router(meeting_router(Store(), Secrets()))
    client = TestClient(app)
    session = str(uuid.uuid4())
    response = client.post('/api/meetings/upload', data={'session_id': session, 'title': 'Reunião'},
                           files={'tab_audio': ('tab.webm', b'tab'), 'mic_audio': ('mic.webm', b'mic')})
    assert response.status_code == 200
    for _ in range(100):
        meeting = client.get(f'/api/meetings/{session}').json()
        if meeting['status'] == 'review':
            break
        time.sleep(.01)
    assert meeting['status'] == 'review'
    meeting['segments'][0]['speaker'] = 'Ana'
    response = client.post(f'/api/meetings/{session}/save', json={'segments': meeting['segments']})
    assert response.status_code == 200
    note = response.json()['saved_path']
    assert 'Ana' in __import__('pathlib').Path(note).read_text(encoding='utf-8')
    assert client.post(f'/api/meetings/{session}/save', json={'segments': meeting['segments']}).json()['saved_path'] == note

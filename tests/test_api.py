import pytest
from fastapi.testclient import TestClient
from brain_scrap.desktop.server import create_app, SettingsStore
from brain_scrap.db import JobStore
from brain_scrap.models import CaptureJob
from brain_scrap.secrets import SecretStore


class Pipeline:
    def __init__(self, store):
        self.store = store
        self.listeners = []
    def submit_url(self, url, trigger):
        return self.store.create_job(CaptureJob(url=url, trigger=trigger))
    def retry_job(self, job_id):
        return self.store.get_job(job_id)
    def test_connections(self):
        return {'message': 'example-secret'}
    def add_listener(self, listener):
        self.listeners.append(listener)
    def remove_listener(self, listener):
        self.listeners.remove(listener)


class Hotkeys:
    def reload_hotkeys(self, keys): self.keys = keys
    def get_status(self): return {'F9': 'registered'}


class Autostart:
    def __init__(self): self.enabled = False
    def is_enabled(self): return self.enabled
    def set_enabled(self, enabled): self.enabled = enabled


@pytest.fixture
def setup(tmp_path):
    jobs = JobStore(tmp_path)
    secrets = SecretStore(tmp_path)
    settings = SettingsStore(tmp_path)
    hotkeys = Hotkeys()
    auto = Autostart()
    pipeline = Pipeline(jobs)
    client = TestClient(create_app(pipeline, settings, secrets, jobs, hotkeys, lambda: 'https://example.org', auto))
    return client, secrets, settings, hotkeys, auto


def test_settings_secret_roundtrip_and_redaction(setup):
    client, secrets, store, hotkeys, auto = setup
    raw = 'example-secret'
    responses = [client.put('/api/secrets', json={'name': 'OPENAI_API_KEY', 'value': raw})]
    assert secrets.get_secret('OPENAI_API_KEY') == raw
    responses += [client.get('/api/settings'), client.get('/api/health'), client.post('/api/test-connections')]
    settings = responses[1].json()['settings']
    settings['desktop']['start_with_windows'] = True
    settings['hotkeys'] = ['F8']
    responses.append(client.put('/api/settings', json=settings))
    assert hotkeys.keys == ['F8'] and auto.enabled
    assert store.load().hotkeys == ['F8']
    assert responses[1].json()['secret_status']['OPENAI_API_KEY']['configured']
    responses.append(client.delete('/api/secrets/OPENAI_API_KEY'))
    assert all(r.status_code == 200 and raw not in r.text for r in responses)


def test_capture_jobs_and_retry(setup):
    client, secrets, *_ = setup
    secrets.set_secret('OPENAI_API_KEY', 'example-secret')
    responses = [client.get('/'), client.get('/static/app.js'), client.post('/api/capture', json={'url': 'https://example.com/example-secret', 'trigger':'manual'}), client.post('/api/capture/active'), client.get('/api/jobs')]
    job_id = responses[2].json()['id']
    responses += [client.post(f'/api/jobs/{job_id}/retry'), client.delete(f'/api/jobs/{job_id}'), client.delete(f'/api/jobs/{job_id}')]
    assert [r.status_code for r in responses] == [200,200,200,200,200,200,200,404]
    assert all('example-secret' not in r.text for r in responses)


def test_translation_settings_and_shortcut_conflicts(setup):
    client, _, store, *_ = setup
    settings = client.get('/api/settings').json()['settings']
    desktop = settings['desktop']
    assert desktop['translation_hotkey'] == 'F7'
    for shortcut in ('F8', 'F9', 'F10', 'Alt+', 'Alt+Ctrl+S'):
        desktop['translation_hotkey'] = shortcut
        assert client.put('/api/settings', json=settings).status_code == 400
    desktop.update(translation_hotkey='F7', suggest_translation=False, translation_provider='chatgpt')
    settings['hotkeys'] = ['F7']
    assert client.put('/api/settings', json=settings).status_code == 200
    saved = store.load().desktop
    assert not saved.translation_hotkey and not saved.suggest_translation
    assert saved.translation_provider == 'chatgpt'


def test_invalid_secrets_and_missing_active(tmp_path):
    jobs=JobStore(tmp_path)
    client=TestClient(create_app(Pipeline(jobs),SettingsStore(tmp_path),SecretStore(tmp_path),jobs))
    assert client.post('/api/capture/active').status_code == 503
    assert client.put('/api/secrets',json={'name':'bad','value':'secret'}).status_code == 400
    assert client.delete('/api/secrets/bad').status_code == 400


def test_validation_does_not_echo_input(setup):
    client, *_ = setup
    raw = 'sensitive-invalid-value'
    for path, payload in [('/api/secrets', {'name': raw, 'value': 123}), ('/api/capture', {'url': [raw]})]:
        response = client.put(path, json=payload) if path == '/api/secrets' else client.post(path, json=payload)
        assert response.status_code == 422
        assert raw not in response.text


def test_tray_autostart_updates_store_and_settings_endpoint(setup):
    from brain_scrap.desktop.tray import BrainScrapTrayApp
    client, _, store, _, auto = setup
    tray = BrainScrapTrayApp(autostart=auto, settings_store=store)
    tray._toggle_autostart(None, None)
    assert auto.enabled and store.load().desktop.start_with_windows
    auto.enabled = False
    result = client.get('/api/settings').json()
    assert result['autostart_enabled'] is False
    assert result['settings']['desktop']['start_with_windows'] is False
    tray._toggle_autostart(None, None)
    assert auto.enabled and store.load().desktop.start_with_windows


def test_header_hotkeys_are_dynamic(setup):
    client, *_ = setup
    html = client.get('/').text
    js = client.get('/static/app.js').text
    assert 'Connecting · F9 / Ctrl+Alt+S' not in html
    assert "api('/api/health')" in js
    assert 'settings?.hotkeys' in js
    assert "'Live · F9 / Ctrl+Alt+S'" not in js
    assert "'Reconnecting · F9 / Ctrl+Alt+S'" not in js

def test_shutdown_callback(tmp_path):
    jobs = JobStore(tmp_path)
    calls = []
    client = TestClient(create_app(Pipeline(jobs), SettingsStore(tmp_path), SecretStore(tmp_path), jobs, shutdown_fn=lambda: calls.append('shutdown')))
    response = client.post('/api/shutdown')
    assert response.status_code == 200 and response.json() == {'status': 'shutting down'}
    assert calls == ['shutdown']


def test_youtube_settings_and_gemini_defaults(setup):
    client, *_ = setup
    data = client.get('/api/settings').json()
    assert data['settings']['apify']['use_for_youtube'] is False
    assert data['settings']['transcription']['provider'] == ''
    assert data['settings']['transcription']['model'] == ''
    assert 'gemini-2.5-flash' in data['presets']['transcription']['gemini']
    settings = data['settings']; settings['apify']['use_for_youtube'] = True
    assert client.put('/api/settings', json=settings).status_code == 200
    assert client.get('/api/settings').json()['settings']['apify']['use_for_youtube'] is True
    html = client.get('/').text
    assert 'apify.use_for_youtube' in html and 'secrets.dpapi.json' in html

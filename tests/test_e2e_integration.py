import os
import subprocess
import sys
import time

from fastapi.testclient import TestClient
from brain_scrap import AppSettings, CapturePipeline, JobStore, SecretStore, SettingsStore
from brain_scrap.desktop.server import create_app
from brain_scrap.formatter import DeterministicFormatter
from brain_scrap.models import ScrapedSource, SourceType


class LocalSource:
    def scrape(self, url):
        return ScrapedSource(url=url, canonical_url=url, source_type=SourceType.web,
                             title='Integration note', text='Local source content')


def test_real_app_capture_and_settings(tmp_path):
    vault = tmp_path / 'vault'
    vault.mkdir()
    settings = SettingsStore(tmp_path / 'data')
    config = AppSettings()
    config.obsidian.vault_path = str(vault)
    settings.save(config)
    secrets = SecretStore(tmp_path / 'data')
    secrets.set_secret('OPENAI_API_KEY', 'temporary-test-secret')
    jobs = JobStore(tmp_path / 'data')
    pipeline = CapturePipeline(settings, secrets, jobs, scraper_router=LocalSource(), formatter=DeterministicFormatter())
    try:
        with TestClient(create_app(pipeline, settings, secrets, jobs)) as client:
            for path in ('/', '/static/styles.css', '/static/app.js', '/api/health'):
                assert client.get(path).status_code == 200
            response = client.get('/api/settings')
            assert response.status_code == 200 and 'temporary-test-secret' not in response.text
            assert response.json()['secret_status']['OPENAI_API_KEY']['configured']
            result = client.post('/api/test-connections')
            assert result.status_code == 200 and result.json()['obsidian_vault']['ok']
            response = client.post('/api/capture', json={'url': 'https://example.org/test'})
            assert response.status_code == 200
            job_id = response.json()['id']
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                job = jobs.get_job(job_id)
                if job.status.value in ('completed', 'failed'):
                    break
                time.sleep(.01)
            assert job.status.value == 'completed', job.error
            assert (vault / 'Domain' / 'General' / 'Integration note.md').read_text(encoding='utf-8').find('Local source content') >= 0
    finally:
        pipeline.shutdown()


def test_browser_visible_page_capture_through_api(tmp_path):
    vault = tmp_path / 'vault'
    vault.mkdir()
    config = AppSettings()
    config.obsidian.vault_path = str(vault)
    secrets = SecretStore(tmp_path / 'data')
    jobs = JobStore(tmp_path / 'data')
    pipeline = CapturePipeline(config, secrets, jobs, formatter=DeterministicFormatter())
    try:
        with TestClient(create_app(pipeline, SettingsStore(tmp_path / 'data'), secrets, jobs)) as client:
            response = client.post('/api/capture-visible-page', json={
                'url': 'https://example.org/article', 'title': 'Visible page', 'text': 'Text from the open tab',
            })
            assert response.status_code == 200
            job_id = response.json()['id']
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                job = jobs.get_job(job_id)
                if job.status.value in ('completed', 'failed'):
                    break
                time.sleep(.01)
            assert job.status.value == 'completed', job.error
            assert job.stage_message == 'partial_content'
            assert 'Text from the open tab' in __import__('pathlib').Path(job.saved_path).read_text(encoding='utf-8')
            assert client.post('/api/capture-visible-page', json={'url': 'http://127.0.0.1/private', 'text': 'test'}).status_code == 400
    finally:
        pipeline.shutdown()


def test_silent_streams(tmp_path):
    env = dict(os.environ, BRAIN_SCRAP_COMMUNITY_DIR=str(tmp_path))
    code = "import sys; sys.stdout=None; sys.stderr=None; from brain_scrap.__main__ import ensure_output_streams; ensure_output_streams(); print('silent safe'); assert not sys.stderr.isatty()"
    result = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert 'silent safe' in (tmp_path / 'logs' / 'brain_scrap.log').read_text(encoding='utf-8')


def test_cli_smoke(tmp_path):
    env = dict(os.environ, BRAIN_SCRAP_COMMUNITY_DIR=str(tmp_path))
    vault = tmp_path / 'vault'
    vault.mkdir()
    config = AppSettings()
    config.obsidian.vault_path = str(vault)
    SettingsStore(tmp_path).save(config)
    for args in (['--help'], ['test-setup']):
        result = subprocess.run([sys.executable, '-m', 'brain_scrap', *args], env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


def test_failed_active_capture_does_not_open_dashboard(monkeypatch):
    from brain_scrap.__main__ import _capture_active_url
    from brain_scrap.desktop.url_capture import UrlCaptureResult
    notices = []
    monkeypatch.setattr('webbrowser.open', lambda *a: (_ for _ in ()).throw(AssertionError('dashboard opened')))
    assert _capture_active_url(lambda: UrlCaptureResult(error='capture failed'), lambda *a: notices.append(a)) is None
    assert notices == [('Brain-Scrap', 'capture failed')]

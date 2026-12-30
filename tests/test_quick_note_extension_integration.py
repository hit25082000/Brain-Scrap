"""Installed unpacked extension, isolated profile and a temporary local app."""
import socket
import threading
import time
from pathlib import Path

import pytest


def test_unpacked_extension_opens_quick_note_without_capturable_url(tmp_path):
    import uvicorn
    from playwright.sync_api import sync_playwright, Error, expect
    from brain_scrap.config import AppSettings
    from brain_scrap.db import JobStore
    from brain_scrap.desktop.server import create_app
    from brain_scrap.pipeline import CapturePipeline, SettingsStore
    from brain_scrap.secrets import SecretStore

    vault = tmp_path / 'vault'; vault.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    store = SettingsStore(tmp_path); jobs = JobStore(tmp_path)
    pipeline = CapturePipeline(store, SecretStore(tmp_path), jobs)
    app = create_app(pipeline, store, SecretStore(tmp_path), jobs)
    sock = socket.socket(); sock.bind(('127.0.0.1', 0)); sock.listen(128)
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True); thread.start()
    try:
        for _ in range(100):
            if server.started: break
            time.sleep(.05)
        assert server.started
        extension = str((Path(__file__).resolve().parents[1] / 'extension').resolve())
        with sync_playwright() as p:
            try:
                context = p.chromium.launch_persistent_context(str(tmp_path / 'profile'), channel='msedge', headless=True,
                    args=['--disable-extensions-except=' + extension, '--load-extension=' + extension])
            except Error as exc:
                pytest.skip(f'Edge indisponível: {exc}')
            try:
                worker = context.service_workers[0] if context.service_workers else context.wait_for_event('serviceworker', timeout=12000)
                worker.evaluate("url => chrome.storage.local.set({backendUrl: url})", f'http://127.0.0.1:{port}')
                context.pages[0].goto('about:blank')
                page = context.new_page(); page.goto(worker.url.rsplit('/', 1)[0] + '/popup.html')
                expect(page.locator('#active-url')).to_contain_text('cannot be captured')
                expect(page.locator('#capture-page')).to_be_disabled()
                with context.expect_page() as opened:
                    page.locator('#quick-note').click()
                editor = opened.value; editor.wait_for_url(f'http://127.0.0.1:{port}/nota-rapida')
                expect(editor.locator('#body')).to_be_visible()
                editor.locator('#body').fill('Pensamento sintético da extensão.')
                editor.locator('#quick-note-form button').click()
                expect(editor.locator('#open')).to_be_visible()
                assert len(list((vault / 'thoughts').glob('*.md'))) == 1
            finally:
                context.close()
    finally:
        server.should_exit = True; thread.join(timeout=10); sock.close(); pipeline.shutdown()

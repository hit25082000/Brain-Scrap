"""Opt-in Windows rendering tests, with synthetic pages and no personal profile."""
import asyncio
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
import textwrap
from zipfile import ZipFile

from PIL import Image
import pytest

from brain_scrap.scrapers.page_loader import render_page, Resource
from brain_scrap.scrapers.website_downloader import full_markdown, WebsiteDownloader

pytestmark = pytest.mark.skipif(os.environ.get('BRAIN_TEST_DESKTOP') != '1',
                                reason='Set BRAIN_TEST_DESKTOP=1 to run Edge and Tk checks')


def test_dynamic_page_and_offline_archive(tmp_path):
    class Synthetic:
        missing = size = count = 0

        def __init__(self, _):
            pass

        async def get(self, url, kind, headers):
            data = {
                'document': ('text/html', b"""<!doctype html><html><head><meta charset="utf-8">
                    <title>Laboratorio</title><link rel="stylesheet" href="/s.css"></head><body>
                    <nav><a href="/about">Menu</a></nav><main><h1>Experimento</h1>
                    <img loading="lazy" src="/img.svg"></main>
                    <script src="/dynamic.js"></script><footer>Fim da pagina</footer></body></html>"""),
                'script': ('text/javascript', b"""document.querySelector('main').insertAdjacentHTML(
                    'beforeend', '<section>Texto inserido pelo JavaScript</section>')"""),
                'stylesheet': ('text/css', b'body{color:#224466;font:18px Arial}main{padding-top:1300px}'),
                'image': ('image/svg+xml', b'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"/>')
            }[kind]
            return Resource(url, data[1], data[0], kind, {'content-type': data[0]})

    page = asyncio.run(render_page('https://example.org/', True, fetcher_type=Synthetic))
    md = full_markdown(page)
    assert 'Texto inserido pelo JavaScript' in md and 'Fim da pagina' in md
    assert '#224466' in page.design['colors']
    assert Image.open(BytesIO(page.screenshot)).height > 1300
    archive = tmp_path / 'test.zip'
    WebsiteDownloader(page).write_zip(archive, md)
    with ZipFile(archive) as z:
        assert z.testzip() is None
        assert any(name.endswith('.svg') for name in z.namelist())
        assert b'Texto inserido pelo JavaScript' in z.read('index.html')
        assert b'<script' not in z.read('index.html')
        assert not page.warnings


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows desktop')
@pytest.mark.parametrize('action', ['both', 'markdown', 'design', 'auto', 'transcript', 'x_archive', 'cancel'])
def test_pythonw_menu_without_browser_or_clipboard(action):
    from brain_scrap.desktop import capture_menu
    import json

    # Exercise the same pythonw pipes and Tk callbacks as the tray, without
    # taking focus, touching the clipboard or posting global keystrokes.
    code = textwrap.dedent("""
        import tkinter as tk, sys, runpy
        main = tk.Tk.mainloop
        class TestWindow(tk.Tk):
            def __init__(self):
                super().__init__()
                self.attributes('-alpha', 0)
            def focus_force(self):
                pass
            def mainloop(self):
                def click():
                    if sys.argv[2] == 'cancel':
                        self.destroy()
                        return
                    body = self.winfo_children()[0]
                    row = body.winfo_children()[3 + int(sys.argv[2])]
                    row.winfo_children()[1].event_generate('<Button-1>')
                self.after(100, click)
                self.after(800, self.destroy)
                main(self)
        tk.Tk = TestWindow
        runpy.run_path(sys.argv[1],run_name='__main__')
    """)
    index = [opt[0] for opt in capture_menu.OPTIONS].index(action) if action != 'cancel' else 'cancel'
    url = 'https://example.org/página?a=1&b=2'
    proc = subprocess.run([str(Path(sys.executable).with_name('pythonw.exe')), '-c', code,
                           capture_menu.__file__, str(index)], input=url.encode(), capture_output=True, timeout=25)
    assert proc.returncode == 0, proc.stderr
    if action == 'cancel':
        assert not proc.stdout
    else:
        assert json.loads(proc.stdout) == [action, url], proc.stderr


def test_dialog_and_dashboard_downloads(tmp_path, monkeypatch):
    import socket
    import threading
    import time
    from unittest.mock import Mock

    from playwright.sync_api import sync_playwright
    import uvicorn

    from brain_scrap import AppSettings, CapturePipeline, SettingsStore, JobStore
    from brain_scrap.desktop.server import create_app
    from brain_scrap.scrapers import page_loader

    settings = AppSettings()
    settings.obsidian.vault_path = str(tmp_path)
    store, jobs = SettingsStore(tmp_path), JobStore(tmp_path)
    store.save(settings)
    secrets = Mock()
    secrets.get_secret.return_value = None
    secrets.get_secret_status.return_value = {}
    hotkeys = Mock()
    hotkeys.get_status.return_value = {key: 'registered' for key in ('F8', 'F9', 'F10')}
    pipeline = CapturePipeline(store, secrets, jobs)
    fake = page_loader.RenderedPage('https://example.org/', 'Aula de design',
        '<html><head></head><body><h1>Aula de design</h1><p>Texto de teste</p></body></html>',
        'https://example.org/')
    monkeypatch.setattr(page_loader, 'load_page', lambda *args: fake)
    app = create_app(pipeline, store, secrets, jobs, hotkey_manager=hotkeys)
    server = uvicorn.Server(uvicorn.Config(app, log_level='error', timeout_graceful_shutdown=3))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        base = 'http://127.0.0.1:' + str(sock.getsockname()[1])
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel='msedge', headless=True)
                page = browser.new_page(viewport={'width': 1250, 'height': 815})
                errors = []
                page.on('pageerror', lambda err: errors.append(str(err)))
                page.goto(base + '/#capturar=https%3A%2F%2Fexample.org%2F')
                dialog = page.get_by_role('dialog')
                dialog.wait_for()
                assert dialog.get_by_role('textbox').input_value() == 'https://example.org/'
                assert dialog.locator('#menu-actions button').count() == 7
                assert dialog.locator('button[value="x_archive"]').inner_text().find('Apify') >= 0
                page.keyboard.press('6')
                page.get_by_text('Informe o link público de um post ou foto do X.').wait_for(timeout=5000)
                assert not jobs.list_jobs()
                if os.environ.get('BRAIN_MENU_PREVIEW'):
                    page.screenshot(path=os.environ['BRAIN_MENU_PREVIEW'])
                page.keyboard.press('Escape')
                assert not dialog.is_visible() and not jobs.list_jobs()
                page.set_viewport_size({'width': 360, 'height': 740})
                page.locator('#url').fill('https://example.org/')
                page.get_by_role('button', name='Escolher captura · F8').click()
                assert dialog.evaluate('d => d.scrollWidth <= d.clientWidth')
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.keyboard.press('Enter')
                link = page.get_by_role('link', name='Baixar site .zip')
                link.wait_for(timeout=10000)
                assert jobs.list_jobs()[0].page_mode == 'both'
                with page.expect_download() as event:
                    link.click()
                with ZipFile(event.value.path()) as archive:
                    assert b'Texto de teste' in archive.read('pagina.md')
                pipeline.submit_visible_page('https://example.org/curation', 'Aplicação de testes',
                                             'Trecho curto de uma fonte sintética.')
                page.get_by_role('button', name='Registrar teste').click(timeout=10000)
                assert dialog.evaluate('d => d.scrollWidth <= d.clientWidth')
                dialog.get_by_label('O que você aplicou?').fill('Comparei duas versões')
                dialog.get_by_label('Qual foi o resultado?').fill('Nenhuma diferença')
                dialog.get_by_role('button', name='Registrar teste').click()
                page.locator('article .badge', has_text='Testado por mim').wait_for(timeout=5000)
                assert len(jobs.list_jobs()) == 2 and jobs.list_jobs()[0].confidence_label == 'Testado por mim'
                assert not errors
                page.close()
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=8)
            pipeline.shutdown()
            jobs._db.close()

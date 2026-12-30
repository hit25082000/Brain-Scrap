from uuid import uuid4

import pytest

from brain_scrap.config import ObsidianSettings
from brain_scrap.storage.personal_notes import save_thought


def test_thought_is_idempotent_and_keeps_independent_sends(tmp_path):
    settings = ObsidianSettings(vault_path=str(tmp_path))
    first_id = str(uuid4())
    first = save_thought(settings, first_id, 'Uma ideia em português', '')
    assert save_thought(settings, first_id, 'Uma ideia em português', '') == (first[0], False)
    second = save_thought(settings, str(uuid4()), 'Outra ideia', first[0].stem)
    assert first[0] != second[0]
    assert 'Uma ideia em português' in first[0].read_text(encoding='utf-8')
    with pytest.raises(ValueError):
        save_thought(settings, first_id, 'Texto diferente', '')


def test_thought_rejects_destination_outside_vault(tmp_path):
    vault = tmp_path / 'vault'
    vault.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    try:
        (vault / 'thoughts').symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('Criação de links simbólicos indisponível neste Windows')
    with pytest.raises(ValueError):
        save_thought(ObsidianSettings(vault_path=str(vault)), str(uuid4()), 'Texto', '')
    assert not list(outside.iterdir())


def test_api_quick_note_links_retries_and_conflict(tmp_path):
    from fastapi.testclient import TestClient
    from brain_scrap.desktop.server import create_app
    from brain_scrap.db import JobStore
    from brain_scrap.pipeline import SettingsStore
    from brain_scrap.secrets import SecretStore
    from brain_scrap.config import AppSettings
    vault = tmp_path / 'cofre'
    (vault / 'Projetos').mkdir(parents=True)
    (vault / 'Temas').mkdir()
    (vault / 'Projetos' / 'Atlas.md').write_text('---\naliases: [Projeto Atlas]\n---\n', encoding='utf-8')
    (vault / 'Temas' / 'Design de serviço.md').write_text('Tema', encoding='utf-8')
    (vault / 'Projetos' / 'P&D [2026].md').write_text('Projeto', encoding='utf-8')
    store = SettingsStore(tmp_path)
    cfg = AppSettings()
    cfg.obsidian.vault_path = str(vault)
    cfg.active_storage = 'webhook'
    cfg.save(tmp_path)
    client = TestClient(create_app(object(), store, SecretStore(tmp_path), JobStore(tmp_path)), base_url='http://localhost')
    sid = str(uuid4())
    data = {'id': sid, 'body': 'Projeto Atlas e Design de serviço e P&D [2026].', 'title': ''}
    first = client.post('/api/quick-notes', json=data)
    assert first.status_code == 201, first.text
    result = first.json()
    note = vault / result['path']
    text = note.read_text(encoding='utf-8')
    assert '[[Projetos/Atlas]]' in text and '[[Temas/Design de serviço]]' in text
    assert 'Projetos/P%26D%20%5B2026%5D.md' in text
    assert result['uri'].startswith('obsidian://open?')
    assert client.post('/api/quick-notes', json=data).status_code == 200
    assert client.get('/api/quick-notes/' + sid).json()['path'] == result['path']
    assert client.post('/api/quick-notes', json={**data, 'body': 'Outro'}).status_code == 409
    assert client.post('/api/quick-notes', json={'id': str(uuid4()), 'body': '  '}).status_code == 400
    assert client.get('/nota-rapida').status_code == 200


def test_resolution_ambiguity_and_existing_links(tmp_path):
    from brain_scrap.storage.personal_notes import resolve_links
    for rel, content in {
        'Projetos/A/Atlas.md': '---\naliases: [AA]\n---\n',
        'Projetos/B/Atlas.md': '---\naliases: [BB]\n---\n',
        'Temas/Onboarding.md': '---\naliases: [Integração]\n---\n',
    }.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
    assert resolve_links(tmp_path, 'Atlas') == []
    assert resolve_links(tmp_path, 'AA e BB e Integração e Onboarding') == [
        '[[Projetos/A/Atlas]]', '[[Projetos/B/Atlas]]', '[[Temas/Onboarding]]']
    assert resolve_links(tmp_path, '[[Projetos/A/Atlas|Atlas]] e AA') == []
    assert resolve_links(tmp_path, '[[Projetos/A/Atlas|Atlas]] e AA', include_existing=True) == ['[[Projetos/A/Atlas]]']
    assert resolve_links(tmp_path, '[Atlas](../Projetos/A/Atlas.md) e AA') == []
    assert resolve_links(tmp_path, 'Projetos/A/Atlas') == ['[[Projetos/A/Atlas]]']
    assert resolve_links(tmp_path, '[[Projetos/A/Atlas|BB]]') == []


def test_editor_through_local_server(tmp_path):
    import socket
    import threading
    import time
    import uvicorn
    from playwright.sync_api import sync_playwright
    from brain_scrap.desktop.server import create_app
    from brain_scrap.db import JobStore
    from brain_scrap.pipeline import SettingsStore
    from brain_scrap.secrets import SecretStore
    from brain_scrap.config import AppSettings
    vault = tmp_path / 'vault'
    vault.mkdir()
    settings = AppSettings()
    settings.obsidian.vault_path = str(vault)
    settings.save(tmp_path)
    app = create_app(object(), SettingsStore(tmp_path), SecretStore(tmp_path), JobStore(tmp_path))
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started: break
            time.sleep(.05)
        assert server.started
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='msedge', headless=True)
            page = browser.new_page(viewport={'width': 375, 'height': 800})
            page.goto(f'http://127.0.0.1:{port}/')
            page.locator('#open-menu').wait_for(state='visible')
            page.locator('#open-menu').click()
            page.locator('#menu-actions button[value=quick_note]').click()
            page.wait_for_url('**/nota-rapida')
            assert page.locator('#body').evaluate('(e) => document.activeElement === e')
            page.fill('#body', 'Ideia sintética em português')
            page.click('#quick-note-form button')
            page.locator('#open').wait_for(state='visible')
            assert page.locator('#open').get_attribute('href').startswith('obsidian://open?')
            assert len(list((vault / 'thoughts').glob('*.md'))) == 1
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            settings.obsidian.vault_path = str(tmp_path / 'missing')
            settings.save(tmp_path)
            page.fill('#body', 'Rascunho preservado')
            page.click('#quick-note-form button')
            page.locator('#status').get_by_text('Não foi possível salvar', exact=False).wait_for()
            assert page.locator('#body').input_value() == 'Rascunho preservado'
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


def test_quick_note_extension_opens_without_active_url():
    import shutil
    import subprocess
    if not shutil.which('node'):
        pytest.skip('Node indisponível')
    script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const source = fs.readFileSync('extension/popup.js', 'utf8').replace('void initialize();', '');
let opened;
const chrome = {storage: {local: {get: async () => ({})}}, tabs: {create: async value => { opened = value.url; }}};
const ctx = {chrome, URL, document: {querySelector: () => null}, fetch: async () => ({ok: true})};
vm.createContext(ctx); vm.runInContext(source, ctx);
(async () => { const button = {disabled:false, setAttribute(){}, removeAttribute(){}};
 await ctx.openTranscript(null, button, false, true);
 assert.equal(opened, 'http://127.0.0.1:18765/nota-rapida'); assert.equal(button.disabled, false);
})().catch(err => {console.error(err); process.exitCode=1});
"""
    result = subprocess.run([shutil.which('node'), '-'], input=script, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_native_menu_quick_note_without_url():
    import json
    import subprocess
    import sys
    import textwrap
    from pathlib import Path
    from brain_scrap.desktop import capture_menu
    if sys.platform != 'win32':
        pytest.skip('Teste do menu nativo Windows')
    code = textwrap.dedent('''
        import tkinter as tk, sys, runpy
        main = tk.Tk.mainloop
        class Window(tk.Tk):
            def __init__(self):
                super().__init__(); self.attributes('-alpha', 0)
            def focus_force(self): pass
            def mainloop(self):
                def click():
                    row = self.winfo_children()[0].winfo_children()[3 + int(sys.argv[2])]
                    row.winfo_children()[1].event_generate('<Button-1>')
                self.after(100, click); self.after(3000, self.destroy); main(self)
        tk.Tk = Window
        runpy.run_path(sys.argv[1], run_name='__main__')
    ''')
    index = next(i for i, option in enumerate(capture_menu.OPTIONS) if option[0] == 'quick_note')
    result = subprocess.run([str(Path(sys.executable).with_name('pythonw.exe')), '-c', code,
                             capture_menu.__file__, str(index)], input=b'', capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ['quick_note', '']


def test_recovers_after_file_saved_before_receipt(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from brain_scrap.desktop.server import create_app
    from brain_scrap.db import JobStore
    from brain_scrap.pipeline import SettingsStore
    from brain_scrap.secrets import SecretStore
    from brain_scrap.config import AppSettings
    vault = tmp_path / 'vault'
    vault.mkdir()
    cfg = AppSettings()
    cfg.obsidian.vault_path = str(vault)
    cfg.save(tmp_path)
    store = JobStore(tmp_path)
    monkeypatch.setattr(store, 'finish_thought', lambda *_: (_ for _ in ()).throw(OSError('falha simulada')))
    payload = {'id': str(uuid4()), 'body': 'Persistência recuperável'}
    first = TestClient(create_app(object(), SettingsStore(tmp_path), SecretStore(tmp_path), store), base_url='http://localhost')
    assert first.post('/api/quick-notes', json=payload).status_code == 400
    assert len(list((vault / 'thoughts').glob('*.md'))) == 1
    restarted = TestClient(create_app(object(), SettingsStore(tmp_path), SecretStore(tmp_path), JobStore(tmp_path)), base_url='http://localhost')
    assert restarted.post('/api/quick-notes', json=payload).status_code == 200
    assert len(list((vault / 'thoughts').glob('*.md'))) == 1


def test_thoughts_not_offered_as_capture_categories(tmp_path):
    from brain_scrap.storage.obsidian import ObsidianVaultStorage
    folder = tmp_path / 'thoughts' / 'subpasta'
    folder.mkdir(parents=True)
    storage = ObsidianVaultStorage(ObsidianSettings(vault_path=str(tmp_path), target_folder='thoughts'))
    assert storage.list_existing_categories() == []

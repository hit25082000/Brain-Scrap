import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from brain_scrap import AppSettings, CapturePipeline, JobStore, SecretStore, SettingsStore, image_gen, quick_chat
from brain_scrap.__main__ import _extra_bindings_for_desktop
from brain_scrap.config import DesktopSettings
from brain_scrap.desktop.capture_menu import OPTIONS
from brain_scrap.desktop.quick_chat_launcher import QuickChatLauncher
from brain_scrap.desktop.server import create_app
from brain_scrap.image_gen import GeneratedImageResult, ImageGenError
from brain_scrap.obsidian_rag import ObsidianVaultRAG
from brain_scrap.quick_chat import (
    QuickChatCitation,
    QuickChatError,
    QuickChatImage,
    QuickChatResponse,
    ask_quick_chat,
    ask_quick_chat_rich,
    sync_obsidian_rag_index,
)


def test_desktop_settings_defaults_assign_f10_to_quick_chat():
    desktop = DesktopSettings()
    assert desktop.quick_chat_hotkey == 'F10'
    assert desktop.transcript_hotkey == ''
    assert desktop.menu_hotkey == 'F8'
    assert desktop.translation_hotkey == 'F7'
    transcript_option = next(opt for opt in OPTIONS if opt[0] == 'transcript')
    assert 'F10' not in transcript_option[2]


def test_legacy_settings_migration_moves_f10_to_quick_chat_and_preserves_custom(tmp_path):
    # Legacy settings.json without quick_chat_hotkey and with transcript_hotkey == 'F10'
    legacy_dir = tmp_path / 'legacy'
    legacy_dir.mkdir()
    (legacy_dir / 'settings.json').write_text(
        json.dumps({'desktop': {'menu_hotkey': 'F8', 'transcript_hotkey': 'F10', 'translation_hotkey': 'F7'}}),
        encoding='utf-8',
    )
    migrated = SettingsStore(legacy_dir).load()
    assert migrated.desktop.quick_chat_hotkey == 'F10'
    assert migrated.desktop.transcript_hotkey == ''

    # Explicit customization (quick_chat_hotkey already present in JSON) must NOT be overridden.
    custom_dir = tmp_path / 'custom'
    custom_dir.mkdir()
    (custom_dir / 'settings.json').write_text(
        json.dumps({
            'desktop': {
                'menu_hotkey': 'F8',
                'quick_chat_hotkey': 'F12',
                'transcript_hotkey': 'F10',
                'translation_hotkey': 'F7',
            }
        }),
        encoding='utf-8',
    )
    preserved = SettingsStore(custom_dir).load()
    assert preserved.desktop.quick_chat_hotkey == 'F12'
    assert preserved.desktop.transcript_hotkey == 'F10'

    # Explicit disable of quick_chat_hotkey with transcript_hotkey == 'F10' is also preserved.
    disabled_dir = tmp_path / 'disabled'
    disabled_dir.mkdir()
    (disabled_dir / 'settings.json').write_text(
        json.dumps({'desktop': {'quick_chat_hotkey': '', 'transcript_hotkey': 'F10'}}),
        encoding='utf-8',
    )
    disabled = SettingsStore(disabled_dir).load()
    assert disabled.desktop.quick_chat_hotkey == ''
    assert disabled.desktop.transcript_hotkey == 'F10'


def test_put_settings_validates_quick_chat_hotkey_conflicts(tmp_path):
    store = SettingsStore(tmp_path)
    secrets = SecretStore(tmp_path)
    jobs = JobStore(tmp_path)
    pipeline = CapturePipeline(store, secrets, jobs)
    try:
        client = TestClient(create_app(pipeline, store, secrets, jobs))
        html = client.get('/').text
        assert 'desktop.quick_chat_hotkey' in html

        base = client.get('/api/settings').json()['settings']
        assert base['desktop']['quick_chat_hotkey'] == 'F10'
        assert base['desktop']['transcript_hotkey'] == ''

        # Conflicts with hotkeys, menu_hotkey, transcript_hotkey, translation_hotkey, and invalid syntax
        for bad in ('F9', 'Ctrl+Alt+S', 'F8', 'F7', 'Alt+'):
            candidate = json.loads(json.dumps(base))
            candidate['desktop']['quick_chat_hotkey'] = bad
            assert client.put('/api/settings', json=candidate).status_code == 400, f'Expected 400 for {bad}'

        # Conflict between quick_chat_hotkey and custom transcript_hotkey
        conflict_transcript = json.loads(json.dumps(base))
        conflict_transcript['desktop']['quick_chat_hotkey'] = 'F11'
        conflict_transcript['desktop']['transcript_hotkey'] = 'F11'
        assert client.put('/api/settings', json=conflict_transcript).status_code == 400

        # Valid custom quick_chat_hotkey and empty disable both succeed
        valid = json.loads(json.dumps(base))
        valid['desktop']['quick_chat_hotkey'] = 'F11'
        assert client.put('/api/settings', json=valid).status_code == 200
        assert store.load().desktop.quick_chat_hotkey == 'F11'

        valid['desktop']['quick_chat_hotkey'] = ''
        assert client.put('/api/settings', json=valid).status_code == 200
        assert store.load().desktop.quick_chat_hotkey == ''
    finally:
        pipeline.shutdown()


def test_ask_quick_chat_openai_multi_turn(tmp_path, monkeypatch):
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY', 'sk-test')
    settings = AppSettings()
    settings.formatter.provider = 'openai'
    settings.formatter.decision_model = 'gpt-6-luna'
    secrets = SecretStore(tmp_path)
    seen = []

    def handler(request):
        payload = json.loads(request.content)
        seen.append((str(request.url), dict(request.headers), payload))
        return httpx.Response(200, json={'choices': [{'message': {'content': 'Use o comando pytest -q.'}}]})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    messages = [
        {'role': 'user', 'content': 'Como rodo testes em Python?'},
        {'role': 'assistant', 'content': 'Use pytest.', 'privacy_version': quick_chat.POLICY_VERSION},
        {'role': 'user', 'content': 'E no modo silencioso?'},
    ]
    reply = ask_quick_chat(messages, settings, secrets, client=client)
    assert reply == 'Use o comando pytest -q.'
    assert len(seen) == 1
    url, headers, payload = seen[0]
    assert url.endswith('/chat/completions')
    assert headers['authorization'] == 'Bearer sk-test'
    assert payload['model'] == 'gpt-6-luna'
    assert payload['store'] is False
    assert payload['reasoning_effort'] == 'none'
    assert payload['messages'][0]['role'] == 'system'
    assert payload['messages'][1:] == [{'role': msg['role'], 'content': msg['content']} for msg in messages]


def test_ask_quick_chat_gemini_multi_turn_and_provider_fallback(tmp_path, monkeypatch):
    for name in ('OPENAI_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GROQ_API_KEY', 'OPENROUTER_API_KEY'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_GEMINI_API_KEY', 'gem-test-key')

    # Even when formatter.provider is 'openai' (no OpenAI key), falls back to configured Gemini key!
    settings = AppSettings()
    settings.formatter.provider = 'openai'
    secrets = SecretStore(tmp_path)
    seen = []

    def handler(request):
        payload = json.loads(request.content)
        seen.append((str(request.url), dict(request.headers), payload))
        return httpx.Response(
            200,
            json={'candidates': [{'content': {'parts': [{'text': 'Resposta rápida do Gemini.'}]}}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    messages = [
        {'role': 'user', 'content': 'Oi'},
        {'role': 'assistant', 'content': 'Olá!', 'privacy_version': quick_chat.POLICY_VERSION},
        {'role': 'user', 'content': 'Me dê uma dica'},
    ]
    reply = ask_quick_chat(messages, settings, secrets, client=client)
    assert reply == 'Resposta rápida do Gemini.'
    url, headers, payload = seen[0]
    assert headers['x-goog-api-key'] == 'gem-test-key'
    assert ':generateContent' in url
    assert [c['role'] for c in payload['contents']] == ['user', 'model', 'user']


def test_ask_quick_chat_raises_friendly_error_without_any_provider(tmp_path, monkeypatch):
    for name in ('OPENAI_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GROQ_API_KEY', 'OPENROUTER_API_KEY'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(quick_chat, '_codex_available', lambda: False)
    settings = AppSettings()
    secrets = SecretStore(tmp_path)

    with pytest.raises(QuickChatError, match='Settings & Keys|ChatGPT'):
        ask_quick_chat([{'role': 'user', 'content': 'Olá'}], settings, secrets)


def test_quick_chat_launcher_and_f10_extra_bindings(monkeypatch):
    spawned = []

    class FakeProcess:
        def __init__(self, args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            self.stdin = io.BytesIO()
            self.closed = False
            self.waited = False
            self._alive = True

        def poll(self):
            return None if self._alive else 0

        def wait(self, timeout=None):
            self.waited = True
            self._alive = False
            return 0

        def terminate(self):
            self._alive = False

    def fake_popen(args, **kwargs):
        proc = FakeProcess(args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr('brain_scrap.desktop.quick_chat_launcher.subprocess.Popen', fake_popen)

    launcher = QuickChatLauncher()
    launcher.trigger('F10')
    launcher.trigger('F10')
    assert len(spawned) == 1
    assert spawned[0].args[-2:] == ['-m', 'brain_scrap.desktop.quick_chat_popup']
    assert spawned[0].stdin.getvalue() == b'open\nopen\n'

    # Restarts subprocess automatically if it exited
    spawned[0]._alive = False
    launcher.trigger('F10')
    assert len(spawned) == 2
    assert spawned[1].stdin.getvalue() == b'open\n'

    launcher.stop()
    assert launcher.process is None
    assert spawned[1].waited is True

    # Extra bindings wire F10 to quick chat by default and omit empty transcript_hotkey
    open_menu, open_transcript, open_chat, trigger_tr = Mock(), Mock(), Mock(), Mock()
    bindings = _extra_bindings_for_desktop(DesktopSettings(), open_menu, open_transcript, open_chat, trigger_tr)
    assert bindings == {'F8': open_menu, 'F10': open_chat, 'F7': trigger_tr}
    assert '' not in bindings


def test_quick_chat_window_native_focus_typing_and_hide(monkeypatch):
    import time
    import tkinter as tk
    from brain_scrap.desktop import quick_chat_popup as popup

    replies = []
    monkeypatch.setattr(popup, 'ask_quick_chat', lambda msgs: (replies.append(msgs) or 'Resposta teste'))
    monkeypatch.setattr(popup, 'active_provider_label', lambda: 'OpenAI · mock')

    root = tk.Tk()
    root.withdraw()
    try:
        popup._configure_scrollbar_style(root)
        chat = popup.QuickChatWindow(root, listen_stdin=False)
        assert not chat.window.overrideredirect()
        assert chat.input_box.cget('state') == 'normal'
        assert str(chat.input_box.cget('takefocus')) in ('1', 'True')

        chat.show()
        root.update()
        assert chat.window.state() != 'withdrawn'

        # Verify input_box and send_btn are actually mapped and visible (never crushed by chat_box)
        assert chat.input_box.winfo_ismapped() == 1
        assert chat.input_box.winfo_width() >= 200
        assert chat.input_box.winfo_height() >= 40
        assert chat.send_btn.winfo_ismapped() == 1
        assert chat.send_btn.winfo_width() >= 40
        assert chat.send_btn.winfo_height() >= 25
        assert chat.window.focus_get() == chat.input_box
        assert chat.window.bind('<F10>')
        assert chat.window.bind('<KeyRelease-F10>')
        assert chat.input_box.bind('<F10>')
        assert chat.input_box.bind('<KeyRelease-F10>')

        # Verify minimum window size still keeps input_box and send_btn visible
        chat.window.geometry('400x340+100+100')
        root.update()
        assert chat.input_box.winfo_width() >= 200
        assert chat.input_box.winfo_height() >= 40
        assert chat.send_btn.winfo_width() >= 40
        assert chat.send_btn.winfo_height() >= 25

        # Verify normal text input and Shift+Enter newline insertion
        chat.input_box.insert('end', 'Olá IA')
        assert chat.input_box.get('1.0', 'end-1c') == 'Olá IA'
        shift_event = SimpleNamespace(state=0x0001)
        assert chat._on_return(shift_event) is None  # does not block Shift+Enter

        # Verify Enter sends message and receives AI reply
        enter_event = SimpleNamespace(state=0x0000)
        assert chat._on_return(enter_event) == 'break'
        deadline = time.monotonic() + 3.0
        while not chat.last_reply and time.monotonic() < deadline:
            root.update()
            time.sleep(0.02)
        assert chat.last_reply == 'Resposta teste'
        assert len(chat.history) == 2
        assert chat.input_box.cget('state') == 'normal'

        # Verify Escape and WM_DELETE_WINDOW hide window without losing conversation history
        chat.hide()
        root.update()
        assert chat.window.state() == 'withdrawn'
        assert len(chat.history) == 2
    finally:
        root.destroy()


def test_desktop_settings_quick_chat_rag_and_image_defaults_and_legacy_load(tmp_path):
    desktop = DesktopSettings()
    assert desktop.quick_chat_obsidian_rag_enabled is True
    assert desktop.quick_chat_image_provider == 'openai'
    assert desktop.quick_chat_image_fallback is True
    assert desktop.quick_chat_obsidian_image_folder == 'Assets'

    # Legacy settings.json without the new quick_chat_* fields must load cleanly with defaults
    (tmp_path / 'settings.json').write_text(
        json.dumps({'desktop': {'menu_hotkey': 'F8', 'quick_chat_hotkey': 'F10'}}),
        encoding='utf-8',
    )
    loaded = AppSettings.load(tmp_path)
    assert loaded.desktop.quick_chat_obsidian_rag_enabled is True
    assert loaded.desktop.quick_chat_image_provider == 'openai'
    assert loaded.desktop.quick_chat_image_fallback is True
    assert loaded.desktop.quick_chat_obsidian_image_folder == 'Assets'


def _make_sample_vault(tmp_path):
    vault = tmp_path / 'ObsidianVault'
    projects = vault / 'Projects'
    projects.mkdir(parents=True)
    (projects / 'BrainScrap.md').write_text(
        '---\n'
        'title: BrainScrap\n'
        'tags:\n'
        '  - python\n'
        '  - rag\n'
        '---\n'
        '# BrainScrap\n\n'
        '## Arquitetura\n'
        'O motor de busca híbrida usa SQLite FTS5 BM25 combinado com embeddings via RRF.\n\n'
        '## Roadmap\n'
        'Integrar busca sob demanda e geração de imagens no chat F10.\n',
        encoding='utf-8',
    )
    return vault


def test_ask_quick_chat_rich_openai_obsidian_search_and_read_loop(tmp_path, monkeypatch):
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY', 'sk-test-openai')
    vault = _make_sample_vault(tmp_path)
    rag = ObsidianVaultRAG(vault_path=vault, db_path=tmp_path / 'rag.db', api_key='')
    rag.sync_index(embed=False)

    settings = AppSettings()
    settings.formatter.provider = 'openai'
    settings.formatter.decision_model = 'gpt-6-luna'
    settings.obsidian.vault_path = str(vault)
    secrets = SecretStore(tmp_path)

    requests_seen = []
    statuses = []

    def handler(request):
        payload = json.loads(request.content)
        requests_seen.append(payload)
        step = len(requests_seen)
        if step == 1:
            return httpx.Response(
                200,
                json={
                    'choices': [{
                        'message': {
                            'role': 'assistant',
                            'content': '',
                            'tool_calls': [{
                                'id': 'call_search_1',
                                'type': 'function',
                                'function': {
                                    'name': 'search_obsidian_notes',
                                    'arguments': json.dumps({
                                        'query': 'arquitetura SQLite',
                                        'folder': 'Projects',
                                        'limit': 5,
                                    }),
                                },
                            }],
                        }
                    }]
                },
            )
        if step == 2:
            return httpx.Response(
                200,
                json={
                    'choices': [{
                        'message': {
                            'role': 'assistant',
                            'content': '',
                            'tool_calls': [{
                                'id': 'call_read_1',
                                'type': 'function',
                                'function': {
                                    'name': 'read_obsidian_note',
                                    'arguments': json.dumps({
                                        'path': 'Projects/BrainScrap.md',
                                        'heading': 'Arquitetura',
                                    }),
                                },
                            }],
                        }
                    }]
                },
            )
        return httpx.Response(
            200,
            json={
                'choices': [{
                    'message': {
                        'role': 'assistant',
                        'content': 'Na nota BrainScrap, a arquitetura usa SQLite FTS5 BM25 com RRF.',
                    }
                }]
            },
        )

    try:
        client = httpx.Client(transport=httpx.MockTransport(handler))
        result = ask_quick_chat_rich(
            [{'role': 'user', 'content': 'Qual a arquitetura do BrainScrap nas minhas notas?'}],
            settings,
            secrets,
            client=client,
            on_status=statuses.append,
            rag_index=rag,
        )

        assert isinstance(result, QuickChatResponse)
        assert result.text == 'Na nota BrainScrap, a arquitetura usa SQLite FTS5 BM25 com RRF.'
        assert len(requests_seen) == 3

        # Verify OpenAI request shape and tools
        first_req = requests_seen[0]
        assert first_req['store'] is False
        assert first_req['reasoning_effort'] == 'none'
        assert first_req['tool_choice'] == 'auto'
        tool_names = [t['function']['name'] for t in first_req['tools']]
        assert tool_names == [
            'search_obsidian_notes',
            'read_obsidian_note',
            'get_obsidian_note_links',
            'generate_image',
        ]

        # Verify tool output returned for search_obsidian_notes
        search_tool_msg = next(m for m in requests_seen[1]['messages'] if m.get('role') == 'tool')
        search_payload = json.loads(search_tool_msg['content'])
        assert search_payload['mode'] == 'lexical'
        assert search_payload['total_notes'] == 1
        assert len(search_payload['hits']) >= 1
        assert search_payload['hits'][0]['path'] == 'Projects/BrainScrap.md'
        assert search_payload['hits'][0]['title'] == 'BrainScrap'

        # Verify tool output returned for read_obsidian_note
        tool_msgs_round3 = [m for m in requests_seen[2]['messages'] if m.get('role') == 'tool']
        assert len(tool_msgs_round3) == 2
        read_payload = json.loads(tool_msgs_round3[1]['content'])
        assert read_payload['path'] == 'Projects/BrainScrap.md'
        assert read_payload['title'] == 'BrainScrap'
        assert 'SQLite FTS5' in read_payload['content']
        assert read_payload['truncated'] is False

        # Citations are populated and deduplicated across search + read
        assert len(result.citations) == 1
        assert isinstance(result.citations[0], QuickChatCitation)
        assert result.citations[0].path == 'Projects/BrainScrap.md'
        assert result.citations[0].title == 'BrainScrap'
        assert result.citations[0].obsidian_uri.startswith('obsidian://open?')

        # Status callbacks emitted
        assert 'Buscando no Obsidian…' in statuses
        assert 'Lendo nota: BrainScrap…' in statuses
        assert any(ev.startswith('search_obsidian_notes:') for ev in result.tool_events)
        assert any(ev.startswith('read_obsidian_note:') for ev in result.tool_events)

        # Wrapper ask_quick_chat remains compatible returning plain str
        simple_client = httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, json={'choices': [{'message': {'content': 'Texto simples.'}}]})
            )
        )
        plain = ask_quick_chat(
            [{'role': 'user', 'content': 'Oi'}],
            settings,
            secrets,
            client=simple_client,
            rag_index=rag,
        )
        assert isinstance(plain, str)
        assert plain == 'Texto simples.'
    finally:
        rag.close()


def test_ask_quick_chat_rich_openai_generate_image_no_base64_leak(tmp_path, monkeypatch):
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY', 'sk-test-openai')
    settings = AppSettings()
    settings.formatter.provider = 'openai'
    settings.formatter.decision_model = 'gpt-6-luna'
    settings.desktop.quick_chat_obsidian_rag_enabled = False
    secrets = SecretStore(tmp_path)

    fake_png = tmp_path / '2026-12-17_gato-astronauta.png'
    fake_png.write_bytes(b'\x89PNG\r\n\x1a\nfake')

    gen_calls = []

    def fake_generate_image(prompt, **kwargs):
        gen_calls.append((prompt, kwargs))
        return GeneratedImageResult(
            path=fake_png,
            provider=kwargs.get('provider') or 'openai',
            model='gpt-image-1',
            prompt=prompt,
            revised_prompt='A detailed astronaut cat floating in space',
            width=1536,
            height=1024,
            fallback_used=False,
        )

    monkeypatch.setattr(image_gen, 'generate_image', fake_generate_image)

    requests_seen = []
    statuses = []

    def handler(request):
        payload = json.loads(request.content)
        requests_seen.append(payload)
        if len(requests_seen) == 1:
            return httpx.Response(
                200,
                json={
                    'choices': [{
                        'message': {
                            'role': 'assistant',
                            'content': '',
                            'tool_calls': [{
                                'id': 'call_img_1',
                                'type': 'function',
                                'function': {
                                    'name': 'generate_image',
                                    'arguments': json.dumps({
                                        'prompt': 'um gato astronauta estiloso',
                                        'aspect_ratio': '16:9',
                                    }),
                                },
                            }],
                        }
                    }]
                },
            )
        return httpx.Response(
            200,
            json={'choices': [{'message': {'role': 'assistant', 'content': 'Pronto, imagem criada!'}}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = ask_quick_chat_rich(
        [{'role': 'user', 'content': 'Gere uma imagem de um gato astronauta em 16:9'}],
        settings,
        secrets,
        client=client,
        on_status=statuses.append,
    )

    assert result.text == 'Pronto, imagem criada!'
    assert statuses == ['Gerando imagem…']

    # Only generate_image tool exposed when obsidian RAG is disabled
    assert [t['function']['name'] for t in requests_seen[0]['tools']] == ['generate_image']

    # Default provider 'openai' from DesktopSettings was used
    assert len(gen_calls) == 1
    assert gen_calls[0][0] == 'um gato astronauta estiloso'
    assert gen_calls[0][1]['provider'] == 'openai'
    assert gen_calls[0][1]['aspect_ratio'] == '16:9'
    assert gen_calls[0][1]['allow_fallback'] is True

    # Tool payload returned to model is compact and NEVER contains base64 data
    tool_msg = next(m for m in requests_seen[1]['messages'] if m.get('role') == 'tool')
    raw_tool_content = tool_msg['content']
    assert 'b64' not in raw_tool_content.lower()
    assert 'base64' not in raw_tool_content.lower()
    assert 'iVBOR' not in raw_tool_content
    tool_data = json.loads(raw_tool_content)
    assert tool_data == {
        'ok': True,
        'provider': 'openai',
        'model': 'gpt-image-1',
        'width': 1536,
        'height': 1024,
        'filename': fake_png.name,
        'fallback_used': False,
    }

    assert len(result.images) == 1
    img = result.images[0]
    assert isinstance(img, QuickChatImage)
    assert img.path == str(fake_png)
    assert img.provider == 'openai'
    assert img.model == 'gpt-image-1'
    assert img.width == 1536
    assert img.height == 1024
    assert img.revised_prompt == 'A detailed astronaut cat floating in space'


def test_ask_quick_chat_rich_gemini_tool_calling_obsidian_and_image(tmp_path, monkeypatch):
    for name in ('OPENAI_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GROQ_API_KEY', 'OPENROUTER_API_KEY'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_GEMINI_API_KEY', 'gem-test-key')

    vault = _make_sample_vault(tmp_path)
    rag = ObsidianVaultRAG(vault_path=vault, db_path=tmp_path / 'rag_gem.db', api_key='')
    rag.sync_index(embed=False)

    fake_png = tmp_path / '2026-12-17_capa.png'
    fake_png.write_bytes(b'\x89PNG\r\n\x1a\nfake')
    gen_calls = []

    def fake_generate_image(prompt, **kwargs):
        gen_calls.append((prompt, kwargs))
        return GeneratedImageResult(
            path=fake_png,
            provider=kwargs.get('provider') or 'gemini',
            model='gemini-2.5-flash-image',
            prompt=prompt,
            revised_prompt=None,
            width=1024,
            height=1024,
            fallback_used=False,
        )

    monkeypatch.setattr(image_gen, 'generate_image', fake_generate_image)

    settings = AppSettings()
    settings.formatter.provider = 'gemini'
    settings.formatter.model = 'gemini-2.5-flash'
    settings.obsidian.vault_path = str(vault)
    secrets = SecretStore(tmp_path)

    requests_seen = []
    statuses = []

    def handler(request):
        payload = json.loads(request.content)
        requests_seen.append(payload)
        step = len(requests_seen)
        if step == 1:
            return httpx.Response(
                200,
                json={
                    'candidates': [{
                        'content': {
                            'role': 'model',
                            'parts': [{
                                'functionCall': {
                                    'name': 'search_obsidian_notes',
                                    'args': {'query': 'Roadmap'},
                                }
                            }],
                        }
                    }]
                },
            )
        if step == 2:
            return httpx.Response(
                200,
                json={
                    'candidates': [{
                        'content': {
                            'role': 'model',
                            'parts': [{
                                'functionCall': {
                                    'name': 'generate_image',
                                    'args': {
                                        'prompt': 'capa minimalista para roadmap',
                                        'aspect_ratio': '1:1',
                                        'provider': 'gemini',
                                    },
                                }
                            }],
                        }
                    }]
                },
            )
        return httpx.Response(
            200,
            json={
                'candidates': [{
                    'content': {
                        'role': 'model',
                        'parts': [{'text': 'Encontrei o Roadmap na nota BrainScrap e criei a capa.'}],
                    }
                }]
            },
        )

    try:
        client = httpx.Client(transport=httpx.MockTransport(handler))
        result = ask_quick_chat_rich(
            [{'role': 'user', 'content': 'Veja meu roadmap no Obsidian e crie uma capa usando Gemini'}],
            settings,
            secrets,
            client=client,
            on_status=statuses.append,
            rag_index=rag,
        )

        assert result.text == 'Encontrei o Roadmap na nota BrainScrap e criei a capa.'
        assert len(requests_seen) == 3

        # Gemini functionDeclarations present and sanitized
        decls = requests_seen[0]['tools'][0]['functionDeclarations']
        assert [d['name'] for d in decls] == [
            'search_obsidian_notes',
            'read_obsidian_note',
            'get_obsidian_note_links',
            'generate_image',
        ]

        # Round 2 contains functionResponse for search_obsidian_notes
        fn_resp_1 = requests_seen[1]['contents'][-1]['parts'][0]['functionResponse']
        assert fn_resp_1['name'] == 'search_obsidian_notes'
        assert fn_resp_1['response']['hits'][0]['title'] == 'BrainScrap'

        # Round 3 contains functionResponse for generate_image without base64
        fn_resp_2 = requests_seen[2]['contents'][-1]['parts'][0]['functionResponse']
        assert fn_resp_2['name'] == 'generate_image'
        assert fn_resp_2['response']['ok'] is True
        assert fn_resp_2['response']['provider'] == 'gemini'

        assert gen_calls[0][1]['provider'] == 'gemini'
        assert len(result.citations) == 1
        assert result.citations[0].title == 'BrainScrap'
        assert len(result.images) == 1
        assert result.images[0].provider == 'gemini'
        assert 'Buscando no Obsidian…' in statuses
        assert 'Gerando imagem…' in statuses
    finally:
        rag.close()


def test_ask_quick_chat_rich_tool_error_resilience_and_round_limit(tmp_path, monkeypatch):
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY', 'sk-test-secret-xyz')
    vault = _make_sample_vault(tmp_path)
    rag = ObsidianVaultRAG(vault_path=vault, db_path=tmp_path / 'rag_err.db', api_key='')
    rag.sync_index(embed=False)

    monkeypatch.setattr(
        image_gen,
        'generate_image',
        lambda *_a, **_kw: (_ for _ in ()).throw(ImageGenError('Falha simulada na imagem (sk-test-secret-xyz)')),
    )

    settings = AppSettings()
    settings.formatter.provider = 'openai'
    settings.formatter.decision_model = 'gpt-6-luna'
    settings.obsidian.vault_path = str(vault)
    secrets = SecretStore(tmp_path)

    # Part A: tool exceptions return {"error": ...} to model without crashing and redact secrets
    err_requests = []

    def err_handler(request):
        payload = json.loads(request.content)
        err_requests.append(payload)
        if len(err_requests) == 1:
            return httpx.Response(
                200,
                json={
                    'choices': [{
                        'message': {
                            'role': 'assistant',
                            'content': '',
                            'tool_calls': [
                                {
                                    'id': 'call_missing_note',
                                    'type': 'function',
                                    'function': {
                                        'name': 'read_obsidian_note',
                                        'arguments': json.dumps({'path': 'NaoExiste.md'}),
                                    },
                                },
                                {
                                    'id': 'call_fail_img',
                                    'type': 'function',
                                    'function': {
                                        'name': 'generate_image',
                                        'arguments': json.dumps({'prompt': 'teste erro'}),
                                    },
                                },
                            ],
                        }
                    }]
                },
            )
        return httpx.Response(
            200,
            json={'choices': [{'message': {'role': 'assistant', 'content': 'Não encontrei a nota nem consegui gerar a imagem.'}}]},
        )

    # Part B: MAX_TOOL_ROUNDS (6) triggers final synthesis call without tools
    loop_requests = []

    def loop_handler(request):
        payload = json.loads(request.content)
        loop_requests.append(payload)
        if 'tools' in payload:
            idx = len(loop_requests)
            return httpx.Response(
                200,
                json={
                    'choices': [{
                        'message': {
                            'role': 'assistant',
                            'content': '',
                            'tool_calls': [{
                                'id': f'call_loop_{idx}',
                                'type': 'function',
                                'function': {
                                    'name': 'search_obsidian_notes',
                                    'arguments': json.dumps({'query': f'BrainScrap {idx}'}),
                                },
                            }],
                        }
                    }]
                },
            )
        return httpx.Response(
            200,
            json={'choices': [{'message': {'role': 'assistant', 'content': 'Síntese final após limite de rodadas.'}}]},
        )

    try:
        res_err = ask_quick_chat_rich(
            [{'role': 'user', 'content': 'Leia NaoExiste e gere uma imagem'}],
            settings,
            secrets,
            client=httpx.Client(transport=httpx.MockTransport(err_handler)),
            rag_index=rag,
        )
        assert res_err.text == 'Não encontrei a nota nem consegui gerar a imagem.'
        tool_msgs = [m for m in err_requests[1]['messages'] if m.get('role') == 'tool']
        assert len(tool_msgs) == 2
        assert 'error' in json.loads(tool_msgs[0]['content'])
        img_err_payload = json.loads(tool_msgs[1]['content'])
        assert 'error' in img_err_payload
        assert 'sk-test-secret-xyz' not in img_err_payload['error']

        res_loop = ask_quick_chat_rich(
            [{'role': 'user', 'content': 'Busque tudo repetidamente'}],
            settings,
            secrets,
            client=httpx.Client(transport=httpx.MockTransport(loop_handler)),
            rag_index=rag,
        )
        assert res_loop.text == 'Síntese final após limite de rodadas.'
        assert len(loop_requests) == quick_chat.MAX_TOOL_ROUNDS + 1
        assert all('tools' in req for req in loop_requests[:-1])
        assert 'tools' not in loop_requests[-1]
        assert 'tool_choice' not in loop_requests[-1]
    finally:
        rag.close()


def test_ask_quick_chat_rich_ollama_unsupported_tools_fallback_and_rag_sync_cache(tmp_path):
    # Part A: Ollama returns 400 when tools are unsupported -> automatically retries without tools
    settings = AppSettings()
    settings.formatter.provider = 'ollama'
    settings.formatter.model = 'llama3.2'
    settings.desktop.quick_chat_obsidian_rag_enabled = False
    secrets = SecretStore(tmp_path)

    seen = []

    def handler(request):
        payload = json.loads(request.content)
        seen.append(payload)
        if 'tools' in payload:
            return httpx.Response(400, json={'error': {'message': 'llama3.2 does not support tools'}})
        return httpx.Response(200, json={'choices': [{'message': {'content': 'Resposta sem tools do Ollama.'}}]})

    res = ask_quick_chat_rich(
        [{'role': 'user', 'content': 'Olá'}],
        settings,
        secrets,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert res.text == 'Resposta sem tools do Ollama.'
    assert len(seen) == 2
    assert 'tools' in seen[0]
    assert 'tools' not in seen[1]

    # Part B: sync_obsidian_rag_index reuses cached ObsidianVaultRAG per (vault_path, db_path)
    vault = _make_sample_vault(tmp_path)
    db_path = tmp_path / 'cached_rag.db'
    settings.obsidian.vault_path = str(vault)
    settings.desktop.quick_chat_obsidian_rag_enabled = True

    stats1 = sync_obsidian_rag_index(settings, embed=False, secrets=secrets, db_path=db_path)
    assert stats1.total_notes == 1
    assert stats1.added_files == 1

    idx1 = quick_chat._get_obsidian_rag_index(settings, secrets, db_path=db_path)
    stats2 = sync_obsidian_rag_index(settings, embed=False, secrets=secrets, db_path=db_path)
    idx2 = quick_chat._get_obsidian_rag_index(settings, secrets, db_path=db_path)
    assert idx1 is idx2
    assert stats2.unchanged_files == 1

    # Clean up cached test instance
    cache_key = (str(vault.resolve()), str(db_path.resolve()))
    with quick_chat._RAG_INDEX_CACHE_LOCK:
        cached = quick_chat._RAG_INDEX_CACHE.pop(cache_key, None)
    if cached is not None:
        cached.close()


def _make_linked_vault(tmp_path):
    vault = tmp_path / 'LinkedVault'
    projects = vault / 'Projects'
    domain = vault / 'Domain'
    projects.mkdir(parents=True)
    domain.mkdir(parents=True)

    (projects / 'Alpha.md').write_text(
        '---\n'
        'title: Projeto Alpha\n'
        'created: 2026-11-01\n'
        'tags:\n'
        '  - projeto\n'
        '---\n'
        '# Projeto Alpha\n\n'
        'Relacionado com [[Arquitetura RAG]] e [[Nota Futura]].\n',
        encoding='utf-8',
    )
    (domain / 'Arquitetura RAG.md').write_text(
        '---\n'
        'title: Arquitetura RAG\n'
        'created: 2026-11-10\n'
        '---\n'
        '# Arquitetura RAG\n\n'
        'Usa [[SQLite FTS5]] para busca lexical.\n',
        encoding='utf-8',
    )
    (domain / 'SQLite FTS5.md').write_text(
        '---\n'
        'title: SQLite FTS5\n'
        'created: 2026-10-20\n'
        '---\n'
        '# SQLite FTS5\n\n'
        'Motor BM25 embutido no Python.\n',
        encoding='utf-8',
    )
    return vault


def test_ask_quick_chat_rich_dates_links_and_2hop_openai_and_gemini(tmp_path, monkeypatch):
    from datetime import datetime

    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY', 'sk-test-openai')
    vault = _make_linked_vault(tmp_path)
    rag = ObsidianVaultRAG(vault_path=vault, db_path=tmp_path / 'linked.db', api_key='')
    rag.sync_index(embed=False)

    settings = AppSettings()
    settings.formatter.provider = 'openai'
    settings.formatter.decision_model = 'gpt-6-luna'
    settings.obsidian.vault_path = str(vault)
    secrets = SecretStore(tmp_path)

    requests_seen = []
    statuses = []

    def openai_handler(request):
        payload = json.loads(request.content)
        requests_seen.append(payload)
        step = len(requests_seen)
        if step == 1:
            return httpx.Response(
                200,
                json={
                    'choices': [{
                        'message': {
                            'role': 'assistant',
                            'content': '',
                            'tool_calls': [{
                                'id': 'call_recent',
                                'type': 'function',
                                'function': {
                                    'name': 'search_obsidian_notes',
                                    'arguments': json.dumps({
                                        'query': '',
                                        'folder': 'Projects',
                                        'sort_by': 'recent',
                                        'limit': 5,
                                    }),
                                },
                            }],
                        }
                    }]
                },
            )
        if step == 2:
            return httpx.Response(
                200,
                json={
                    'choices': [{
                        'message': {
                            'role': 'assistant',
                            'content': '',
                            'tool_calls': [
                                {
                                    'id': 'call_read_alpha',
                                    'type': 'function',
                                    'function': {
                                        'name': 'read_obsidian_note',
                                        'arguments': json.dumps({'path': 'Projects/Alpha.md'}),
                                    },
                                },
                                {
                                    'id': 'call_links_alpha',
                                    'type': 'function',
                                    'function': {
                                        'name': 'get_obsidian_note_links',
                                        'arguments': json.dumps({
                                            'path': 'Projects/Alpha.md',
                                            'direction': 'both',
                                            'include_2hop': True,
                                        }),
                                    },
                                },
                            ],
                        }
                    }]
                },
            )
        return httpx.Response(
            200,
            json={'choices': [{'message': {'role': 'assistant', 'content': 'Projeto Alpha conecta-se a Arquitetura RAG e SQLite FTS5.'}}]},
        )

    try:
        res = ask_quick_chat_rich(
            [{'role': 'user', 'content': 'Mostre notas recentes em Projects e suas conexões'}],
            settings,
            secrets,
            client=httpx.Client(transport=httpx.MockTransport(openai_handler)),
            on_status=statuses.append,
            rag_index=rag,
        )
        assert 'Projeto Alpha' in res.text
        today = datetime.now().strftime('%Y-%m-%d')
        assert f'Data atual: {today}.' in requests_seen[0]['messages'][0]['content']

        search_msg = next(m for m in requests_seen[1]['messages'] if m.get('role') == 'tool')
        search_data = json.loads(search_msg['content'])
        hit = search_data['hits'][0]
        assert hit['created_at'] == '2026-11-01'
        assert hit['modified_at']
        assert hit['links_out_count'] == 2
        assert 'Domain/Arquitetura RAG' in hit['linked_notes']

        tool_msgs = [m for m in requests_seen[2]['messages'] if m.get('role') == 'tool']
        read_data = json.loads(tool_msgs[1]['content'])
        assert read_data['created_at'] == '2026-11-01'
        assert read_data['modified_at']
        assert len(read_data['outgoing_links']) == 2

        links_data = json.loads(tool_msgs[2]['content'])
        assert links_data['path'] == 'Projects/Alpha.md'
        assert any(item.get('path') == 'Domain/Arquitetura RAG.md' for item in links_data['outgoing_links'])
        assert any(item.get('path') == 'Domain/SQLite FTS5.md' for item in links_data['second_hop'])

        assert any(s.startswith('Mapeando links:') for s in statuses)
        assert res.citations[0].created_at == '2026-11-01'
        assert res.citations[0].modified_at

        # Also verify get_obsidian_note_links works in Gemini tool-calling loop
        monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_GEMINI_API_KEY', 'gem-key')
        settings.formatter.provider = 'gemini'
        settings.formatter.model = 'gemini-2.5-flash'
        gem_requests = []

        def gemini_handler(request):
            payload = json.loads(request.content)
            gem_requests.append(payload)
            if len(gem_requests) == 1:
                return httpx.Response(
                    200,
                    json={
                        'candidates': [{
                            'content': {
                                'role': 'model',
                                'parts': [{
                                    'functionCall': {
                                        'name': 'get_obsidian_note_links',
                                        'args': {'path': 'Domain/Arquitetura RAG.md', 'direction': 'backlinks'},
                                    }
                                }],
                            }
                        }]
                    },
                )
            return httpx.Response(
                200,
                json={
                    'candidates': [{
                        'content': {
                            'role': 'model',
                            'parts': [{'text': 'Projeto Alpha aponta para Arquitetura RAG.'}],
                        }
                    }]
                },
            )

        gem_res = ask_quick_chat_rich(
            [{'role': 'user', 'content': 'Quem aponta para Arquitetura RAG?'}],
            settings,
            secrets,
            client=httpx.Client(transport=httpx.MockTransport(gemini_handler)),
            rag_index=rag,
        )
        assert 'Projeto Alpha' in gem_res.text
        fn_resp = gem_requests[1]['contents'][-1]['parts'][0]['functionResponse']
        assert fn_resp['name'] == 'get_obsidian_note_links'
        assert fn_resp['response']['backlinks'][0]['path'] == 'Projects/Alpha.md'
    finally:
        rag.close()


def test_ask_quick_chat_rich_pasted_images_openai_and_gemini(tmp_path, monkeypatch):
    from PIL import Image

    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY', 'sk-test-openai')
    monkeypatch.setenv('BRAIN_SCRAP_COMMUNITY_GEMINI_API_KEY', 'gem-test-key')
    secrets = SecretStore(tmp_path)

    pil_img = Image.new('RGB', (2000, 1000), (40, 120, 220))
    encoded = quick_chat.encode_input_image(pil_img, name='print.png')
    assert encoded['mime_type'] == 'image/png'
    assert encoded['width'] == quick_chat.MAX_INPUT_IMAGE_DIMENSION
    assert encoded['height'] == 800
    assert encoded['data_b64']

    # OpenAI multimodal content array + image-only message default prompt
    settings = AppSettings()
    settings.formatter.provider = 'openai'
    settings.formatter.decision_model = 'gpt-6-luna'
    settings.desktop.quick_chat_obsidian_rag_enabled = False

    openai_seen = []

    def openai_handler(request):
        openai_seen.append(json.loads(request.content))
        return httpx.Response(200, json={'choices': [{'message': {'content': 'Vejo um retângulo azul.'}}]})

    res_oa = ask_quick_chat_rich(
        [{'role': 'user', 'content': '', 'images': [encoded]}],
        settings,
        secrets,
        client=httpx.Client(transport=httpx.MockTransport(openai_handler)),
        enable_tools=False,
    )
    assert res_oa.text == 'Vejo um retângulo azul.'
    user_msg = openai_seen[0]['messages'][1]
    assert isinstance(user_msg['content'], list)
    assert user_msg['content'][0] == {'type': 'text', 'text': 'Analise esta imagem.'}
    assert user_msg['content'][1]['type'] == 'image_url'
    assert user_msg['content'][1]['image_url']['url'].startswith('data:image/png;base64,')

    # Gemini multimodal inlineData part
    settings.formatter.provider = 'gemini'
    settings.formatter.model = 'gemini-2.5-flash'
    gemini_seen = []

    def gemini_handler(request):
        gemini_seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={'candidates': [{'content': {'parts': [{'text': 'Imagem azul recebida.'}]}}]},
        )

    res_gem = ask_quick_chat_rich(
        [{'role': 'user', 'content': 'Que cor é essa?', 'images': [encoded]}],
        settings,
        secrets,
        client=httpx.Client(transport=httpx.MockTransport(gemini_handler)),
        enable_tools=False,
    )
    assert res_gem.text == 'Imagem azul recebida.'
    gem_parts = gemini_seen[0]['contents'][0]['parts']
    assert gem_parts[0] == {'text': 'Que cor é essa?'}
    assert gem_parts[1]['inlineData']['mimeType'] == 'image/png'
    assert gem_parts[1]['inlineData']['data'] == encoded['data_b64']

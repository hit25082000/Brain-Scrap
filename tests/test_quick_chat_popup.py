from __future__ import annotations

import json
from pathlib import Path
import queue
import subprocess
import sys
import textwrap
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import pytest

from brain_scrap.config import AppSettings
from brain_scrap.desktop import quick_chat_popup as popup
from brain_scrap.obsidian_rag import SyncStats
from brain_scrap.quick_chat import (
    QuickChatCitation,
    QuickChatError,
    QuickChatImage,
    QuickChatResponse,
)


def _make_png(path: Path, size: tuple[int, int] = (1024, 512), color: tuple[int, int, int] = (90, 60, 180)) -> Path:
    img = Image.new('RGB', size, color)
    img.save(path, format='PNG')
    return path


class _FakeWidget:
    def __init__(self, **initial):
        self.config = dict(initial)
        self.focused = False
        self.exists = True

    def configure(self, **kwargs):
        self.config.update(kwargs)

    def cget(self, key):
        return self.config.get(key)

    def focus_set(self):
        self.focused = True

    def winfo_exists(self):
        return self.exists

    def destroy(self):
        self.exists = False


class _FakeTextWidget(_FakeWidget):
    def __init__(self, initial_text: str = ''):
        super().__init__(state='normal')
        self.buffer = initial_text
        self.inserts: list[tuple[str, object]] = []
        self.seen: list[str] = []
        self.tag_configs: dict[str, dict] = {}
        self.tag_binds: dict[tuple[str, str], object] = {}

    def get(self, _start, _end):
        return self.buffer

    def delete(self, _start, _end):
        self.buffer = ''

    def insert(self, _index, text, tags=None):
        self.buffer += text
        self.inserts.append((text, tags))

    def see(self, index):
        self.seen.append(index)

    def tag_configure(self, name, **kwargs):
        self.tag_configs[name] = kwargs

    def tag_bind(self, name, sequence, func):
        self.tag_binds[(name, sequence)] = func

    def tag_delete(self, *names):
        for name in names:
            self.tag_configs.pop(name, None)


class _FakeRoot:
    def __init__(self):
        self.clipboard = ''
        self.scheduled: list[tuple[int, object]] = []

    def after(self, delay_ms, callback):
        token = f'after-{len(self.scheduled)}'
        self.scheduled.append((delay_ms, callback))
        return token

    def after_cancel(self, _token):
        pass

    def clipboard_clear(self):
        self.clipboard = ''

    def clipboard_append(self, text):
        self.clipboard += text


def _make_headless_chat_stub(initial_input: str = '') -> popup.QuickChatWindow:
    """Create a QuickChatWindow instance wired to lightweight fake Tk widgets (no Tk root needed)."""
    chat = object.__new__(popup.QuickChatWindow)
    chat.root = _FakeRoot()
    chat.window = _FakeWidget()
    chat.window.state = lambda: 'normal'  # type: ignore[attr-defined]
    chat.history = []
    chat.last_reply = ''
    chat.generation = 0
    chat._busy = False
    chat._syncing = False
    chat._showing_hint = True
    chat._photo_refs = []
    chat._embedded_widgets = []
    chat._citation_tags = []
    chat._citation_counter = 0
    chat._pending_images = []
    chat._pending_thumb_refs = []
    chat._pending_bar = None
    chat._ui_thread = threading.current_thread()
    chat._ui_callbacks = queue.SimpleQueue()
    chat.commands = queue.SimpleQueue()
    chat.results = queue.SimpleQueue()
    chat._copy_reset_after = None
    chat._status_reset_after = None
    chat._focus_after = None
    chat._poll_after = None
    chat.status_lbl = _FakeWidget(text='Pronto')
    chat.copy_btn = _FakeWidget(text='Copiar', state='disabled')
    chat.sync_btn = _FakeWidget(text='Notas', state='normal')
    chat.clear_btn = _FakeWidget(text='Limpar', state='normal')
    chat.send_btn = _FakeWidget(text='Enviar', state='normal')
    chat.chat_box = _FakeTextWidget(popup.WELCOME_HINT)
    chat.input_box = _FakeTextWidget(initial_input)
    return chat


def _wait_stub(chat: popup.QuickChatWindow, predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        chat._drain_ui_callbacks()
        chat._drain_results()
        if predicate():
            return True
        time.sleep(0.01)
    chat._drain_ui_callbacks()
    chat._drain_results()
    return bool(predicate())


# ---------------------------------------------------------------------------
# Pure Markdown parsing tests
# ---------------------------------------------------------------------------

def test_parse_inline_markdown_segments_plain_bold_code_and_edge_cases():
    assert popup.parse_inline_markdown_segments('') == []
    assert popup.parse_inline_markdown_segments('Texto simples sem markdown.') == [
        ('Texto simples sem markdown.', 'text'),
    ]
    assert popup.parse_inline_markdown_segments('Veja **isso** e rode `pytest -q` agora.') == [
        ('Veja ', 'text'),
        ('isso', 'bold'),
        (' e rode ', 'text'),
        ('pytest -q', 'code'),
        (' agora.', 'text'),
    ]
    # Code spans take precedence over ** inside backticks
    assert popup.parse_inline_markdown_segments('Use `**literal**` com **destaque**.') == [
        ('Use ', 'text'),
        ('**literal**', 'code'),
        (' com ', 'text'),
        ('destaque', 'bold'),
        ('.', 'text'),
    ]
    # Unclosed markers and spaced ** remain clean literal text
    assert popup.parse_inline_markdown_segments('2 ** 3 ** 4 e **aberto') == [
        ('2 ** 3 ** 4 e **aberto', 'text'),
    ]


def test_parse_markdown_lines_headings_bullets_fences_and_paragraphs():
    sample = (
        '## Resumo do Projeto\n'
        'Status atual com **sucesso** e `pytest`.\n'
        '- Primeiro item com **negrito**\n'
        '  * Subitem com `codigo`\n'
        '```python\n'
        'print("ok")\n'
        '```\n'
        'Texto final limpo.'
    )
    lines = popup.parse_markdown_lines(sample)
    assert [(line.kind, line.segments) for line in lines] == [
        ('heading', [('Resumo do Projeto', 'text')]),
        ('paragraph', [('Status atual com ', 'text'), ('sucesso', 'bold'), (' e ', 'text'), ('pytest', 'code'), ('.', 'text')]),
        ('bullet', [('Primeiro item com ', 'text'), ('negrito', 'bold')]),
        ('bullet', [('Subitem com ', 'text'), ('codigo', 'code')]),
        ('code_block', [('print("ok")', 'code')]),
        ('paragraph', [('Texto final limpo.', 'text')]),
    ]
    assert lines[0].level == 2
    assert lines[2].indent == 0
    assert lines[3].indent == 1


# ---------------------------------------------------------------------------
# Caption, citation label, and image resizing helpers
# ---------------------------------------------------------------------------

def test_format_image_caption_and_fallback():
    primary = QuickChatImage(
        path='img.png',
        provider='openai',
        model='gpt-image-1',
        prompt='gato',
        width=1024,
        height=1024,
        fallback_used=False,
    )
    assert popup.format_image_caption(primary) == 'openai · gpt-image-1 · 1024×1024'

    fallback = QuickChatImage(
        path='img2.png',
        provider='openai',
        model='dall-e-3',
        prompt='gato',
        width=1792,
        height=1024,
        fallback_used=True,
    )
    assert popup.format_image_caption(fallback) == 'openai · dall-e-3 · 1792×1024 (fallback)'


def test_format_citation_label():
    c1 = QuickChatCitation(path='Projects/BrainScrap.md', title='BrainScrap', heading='Arquitetura')
    assert popup.format_citation_label(c1) == 'BrainScrap › Arquitetura'

    c2 = QuickChatCitation(path='Projects/BrainScrap.md', title='BrainScrap', heading='BrainScrap')
    assert popup.format_citation_label(c2) == 'BrainScrap'

    c3 = QuickChatCitation(path='Domain/Notas_Diarias.md', title='', heading='')
    assert popup.format_citation_label(c3) == 'Notas_Diarias'

    c4 = QuickChatCitation(
        path='Projects/BrainScrap.md',
        title='BrainScrap',
        heading='Arquitetura',
        modified_at='2026-12-17',
    )
    assert popup.format_citation_label(c4) == 'BrainScrap › Arquitetura (2026-12-17)'

    c5 = QuickChatCitation(path='Projects/BrainScrap.md', title='BrainScrap', modified_at='2026-12-15')
    assert popup.format_citation_label(c5) == 'BrainScrap (2026-12-15)'


def test_grab_clipboard_images_supports_pil_files_and_text_passthrough(tmp_path):
    # Direct PIL image (e.g., Win+Shift+S screenshot)
    pil = Image.new('RGB', (120, 80), (15, 25, 35))
    direct = popup.grab_clipboard_images(grabber=lambda: pil)
    assert len(direct) == 1
    assert direct[0][0].size == (120, 80)
    assert direct[0][1] == 'Imagem colada'

    # Explorer file list containing image + non-image
    png_file = _make_png(tmp_path / 'diagrama.png', size=(64, 64))
    txt_file = tmp_path / 'notas.txt'
    txt_file.write_text('texto', encoding='utf-8')
    from_files = popup.grab_clipboard_images(grabber=lambda: [str(txt_file), str(png_file)])
    assert len(from_files) == 1
    assert from_files[0][0].size == (64, 64)
    assert from_files[0][1] == 'diagrama.png'

    # Empty or text clipboard returns [] so standard text paste proceeds
    assert popup.grab_clipboard_images(grabber=lambda: None) == []
    assert popup.grab_clipboard_images(grabber=lambda: 'apenas texto') == []


def test_paste_image_and_send_multimodal_message_on_stub(monkeypatch):
    seen_calls = []

    def fake_ask_rich(messages, **kwargs):
        seen_calls.append(messages)
        return QuickChatResponse(text='Imagem analisada com sucesso.')

    monkeypatch.setattr(popup, 'ask_quick_chat_rich', fake_ask_rich)
    monkeypatch.setattr(popup, 'active_provider_label', lambda: 'OpenAI · gpt-6-luna')

    chat = _make_headless_chat_stub('')

    # Plain text clipboard -> returns None (does not block normal Ctrl+V)
    monkeypatch.setattr(popup, 'grab_clipboard_images', lambda: [])
    assert chat._on_paste() is None
    assert chat._pending_images == []

    # Image clipboard -> attaches pending image and returns 'break'
    sample_img = Image.new('RGB', (320, 200), (80, 40, 140))
    monkeypatch.setattr(popup, 'grab_clipboard_images', lambda: [(sample_img, 'Imagem colada')])
    assert chat._on_paste() == 'break'
    assert len(chat._pending_images) == 1
    assert chat._pending_images[0]['width'] == 320
    assert chat._pending_images[0]['height'] == 200

    # Send with image only (empty input box) works and passes encoded image to ask_quick_chat_rich
    chat.send_message()
    assert _wait_stub(chat, lambda: not chat._busy and bool(chat.last_reply))
    assert chat._pending_images == []
    assert chat.last_reply == 'Imagem analisada com sucesso.'
    assert len(seen_calls) == 1
    sent_msg = seen_calls[0][0]
    assert sent_msg['role'] == 'user'
    assert sent_msg['content'] == 'Analise esta imagem.'
    assert len(sent_msg['images']) == 1
    assert sent_msg['images'][0]['mime_type'] == 'image/png'
    assert sent_msg['images'][0]['data_b64']


def test_resize_image_for_chat_preserves_aspect_ratio_and_bounds():
    landscape = Image.new('RGB', (1536, 1024), (10, 20, 30))
    resized_l = popup.resize_image_for_chat(landscape)
    assert resized_l.width == popup.IMAGE_MAX_W
    assert resized_l.height <= popup.IMAGE_MAX_H
    assert abs((resized_l.width / resized_l.height) - (1536 / 1024)) < 0.02

    portrait = Image.new('RGB', (1024, 1536), (10, 20, 30))
    resized_p = popup.resize_image_for_chat(portrait)
    assert resized_p.height == popup.IMAGE_MAX_H
    assert resized_p.width <= popup.IMAGE_MAX_W
    assert abs((resized_p.width / resized_p.height) - (1024 / 1536)) < 0.02

    small = Image.new('RGB', (200, 150), (10, 20, 30))
    resized_s = popup.resize_image_for_chat(small)
    assert resized_s.size == (200, 150)


# ---------------------------------------------------------------------------
# Action helpers (Abrir, Pasta, Copiar, Salvar no Obsidian, Abrir nota)
# ---------------------------------------------------------------------------

def test_image_and_citation_action_helpers(tmp_path):
    img_path = _make_png(tmp_path / 'sample.png', size=(64, 64))

    # Abrir
    opener = Mock()
    assert popup.open_image_file(img_path, opener=opener) == img_path
    opener.assert_called_once_with(str(img_path))

    with pytest.raises(FileNotFoundError):
        popup.open_image_file(tmp_path / 'missing.png', opener=opener)

    # Pasta
    popen = Mock()
    cmd = popup.reveal_in_explorer(img_path, popen=popen)
    assert cmd == ['explorer', '/select,', str(img_path)]
    popen.assert_called_once_with(['explorer', '/select,', str(img_path)])

    # Copiar
    copier = Mock()
    assert popup.copy_image_file_to_clipboard(img_path, copier=copier) == img_path
    copier.assert_called_once_with(img_path)

    # Salvar no Obsidian
    vault_dir = tmp_path / 'Vault'
    vault_dir.mkdir()
    settings = AppSettings()
    settings.obsidian.vault_path = str(vault_dir)
    settings.desktop.quick_chat_obsidian_image_folder = 'Assets/AI'

    saved_path, wiki_embed = popup.save_image_file_to_obsidian(img_path, settings=settings)
    assert saved_path.is_file()
    assert saved_path.parent == (vault_dir / 'Assets' / 'AI').resolve()
    assert wiki_embed == f'![[{saved_path.name}]]'

    empty_settings = AppSettings()
    empty_settings.obsidian.vault_path = ''
    with pytest.raises(ValueError, match='Obsidian'):
        popup.save_image_file_to_obsidian(img_path, settings=empty_settings)

    # Abrir nota Obsidian via URI
    uri_opener = Mock()
    c_uri = QuickChatCitation(
        path='Projects/App.md',
        title='App',
        obsidian_uri='obsidian://open?vault=Vault&file=Projects%2FApp',
    )
    opened = popup.open_obsidian_citation(c_uri, vault_path=vault_dir, opener=uri_opener)
    assert opened == c_uri.obsidian_uri
    uri_opener.assert_called_once_with(c_uri.obsidian_uri)

    # Fallback para arquivo .md quando obsidian_uri está vazio
    file_opener = Mock()
    c_fallback = QuickChatCitation(path='Projects/App.md', title='App', obsidian_uri='')
    opened_path = popup.open_obsidian_citation(c_fallback, vault_path=vault_dir, opener=file_opener)
    assert opened_path == str(vault_dir / 'Projects/App.md')
    file_opener.assert_called_once_with(str(vault_dir / 'Projects/App.md'))


# ---------------------------------------------------------------------------
# Fast in-process QuickChatWindow controller flow tests (no Tk display needed)
# ---------------------------------------------------------------------------

def test_send_message_calls_ask_quick_chat_rich_delivers_text_citations_images_and_live_status(tmp_path, monkeypatch):
    vault_dir = tmp_path / 'ObsidianVault'
    vault_dir.mkdir()
    img_path = _make_png(tmp_path / 'generated.png', size=(800, 600))

    settings = AppSettings()
    settings.obsidian.vault_path = str(vault_dir)
    settings.desktop.quick_chat_obsidian_image_folder = 'Assets'

    seen_calls = []
    seen_statuses = []
    rendered_images = []
    release_worker = threading.Event()
    status_emitted = threading.Event()

    citation = QuickChatCitation(
        path='Projects/BrainScrap.md',
        title='BrainScrap',
        heading='Arquitetura',
        obsidian_uri='obsidian://open?vault=ObsidianVault&file=Projects%2FBrainScrap',
    )
    image = QuickChatImage(
        path=str(img_path),
        provider='openai',
        model='gpt-image-1',
        prompt='capa clean',
        width=800,
        height=600,
        fallback_used=False,
    )

    def fake_ask_quick_chat_rich(messages, *, settings=None, on_status=None, enable_tools=True, **kwargs):
        seen_calls.append({
            'messages': messages,
            'settings': settings,
            'enable_tools': enable_tools,
        })
        if on_status:
            on_status('Buscando no Obsidian…')
            on_status('Lendo nota: BrainScrap…')
            on_status('Gerando imagem…')
        status_emitted.set()
        release_worker.wait(timeout=2.0)
        return QuickChatResponse(
            text='## Resumo\nVeja **detalhes** com `pytest`.\n- Ponto 1',
            citations=[citation],
            images=[image],
        )

    monkeypatch.setattr(popup, 'ask_quick_chat_rich', fake_ask_quick_chat_rich)
    monkeypatch.setattr(popup, 'active_provider_label', lambda: 'OpenAI · gpt-6-luna')
    monkeypatch.setattr(popup.AppSettings, 'load', classmethod(lambda cls: settings))

    chat = _make_headless_chat_stub('Consulte BrainScrap e crie uma capa')
    orig_set_status = chat._set_status
    chat._set_status = lambda msg: (seen_statuses.append(msg), orig_set_status(msg))  # type: ignore[method-assign]
    chat._render_image_block = lambda img: rendered_images.append(img)  # type: ignore[method-assign]

    try:
        chat.send_message()
        assert chat._busy is True
        assert status_emitted.wait(timeout=2.0)
        assert _wait_stub(chat, lambda: 'Gerando imagem…' in seen_statuses)
        assert 'Buscando no Obsidian…' in seen_statuses
        assert 'Lendo nota: BrainScrap…' in seen_statuses

        release_worker.set()
        assert _wait_stub(chat, lambda: not chat._busy and bool(chat.last_reply))

        assert len(seen_calls) == 1
        assert seen_calls[0]['enable_tools'] is True
        assert seen_calls[0]['settings'] is settings
        assert seen_calls[0]['messages'] == [{'role': 'user', 'content': 'Consulte BrainScrap e crie uma capa'}]

        assert chat._busy is False
        assert chat.send_btn.cget('state') == 'normal'
        assert chat.status_lbl.cget('text') == 'Pronto · OpenAI · gpt-6-luna'
        assert chat.last_reply == '## Resumo\nVeja **detalhes** com `pytest`.\n- Ponto 1'
        assert rendered_images == [image]
        assert len(chat._citation_tags) == 1
        assert 'Notas consultadas:' in chat.chat_box.buffer
        assert 'BrainScrap › Arquitetura' in chat.chat_box.buffer
        assert '• Ponto 1' in chat.chat_box.buffer

        # Verify action callbacks on stub (Copiar & Salvar no Obsidian & Citation click)
        copied = []
        opened = []
        monkeypatch.setattr(popup, 'copy_image_to_clipboard_windows', lambda p: copied.append(Path(p)))
        monkeypatch.setattr(popup.os, 'startfile', lambda target: opened.append(target), raising=False)

        copy_btn = _FakeWidget(text='Copiar')
        chat._on_copy_image(img_path, copy_btn)  # type: ignore[arg-type]
        assert copied == [img_path]
        assert copy_btn.cget('text') == 'Copiado!'

        obs_btn = _FakeWidget(text='Salvar no Obsidian')
        chat._on_save_image_to_obsidian(img_path, obs_btn)  # type: ignore[arg-type]
        saved_files = list((vault_dir / 'Assets').glob('*.png'))
        assert len(saved_files) == 1
        assert chat.root.clipboard == f'![[{saved_files[0].name}]]'
        assert chat.status_lbl.cget('text') == 'Salvo no Obsidian (link copiado)'

        chat._on_citation_click(citation)
        assert opened[-1] == citation.obsidian_uri
    finally:
        release_worker.set()


def test_send_message_always_resets_busy_and_restores_provider_label_on_errors(monkeypatch):
    monkeypatch.setattr(popup, 'active_provider_label', lambda: 'Gemini · gemini-2.0-flash')

    chat = _make_headless_chat_stub('Pergunta 1')
    monkeypatch.setattr(
        popup,
        'ask_quick_chat_rich',
        lambda *a, **k: (_ for _ in ()).throw(QuickChatError('Erro amigável simulado.')),
    )
    chat.send_message()
    assert _wait_stub(chat, lambda: not chat._busy)
    assert chat._busy is False
    assert chat.send_btn.cget('state') == 'normal'
    assert chat.status_lbl.cget('text') == 'Pronto · Gemini · gemini-2.0-flash'
    assert 'Erro amigável simulado.' in chat.chat_box.buffer
    assert chat.history == []

    # Unexpected exception also resets _busy and restores provider_label in finally
    chat.input_box.buffer = 'Pergunta 2'
    monkeypatch.setattr(
        popup,
        'ask_quick_chat_rich',
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError('unexpected failure')),
    )
    chat.send_message()
    assert _wait_stub(chat, lambda: not chat._busy)
    assert chat._busy is False
    assert chat.send_btn.cget('state') == 'normal'
    assert chat.status_lbl.cget('text') == 'Pronto · Gemini · gemini-2.0-flash'


def test_manual_obsidian_sync_updates_status_without_blocking(monkeypatch):
    sync_calls = []

    def fake_sync(*, settings=None, on_progress=None, **kwargs):
        sync_calls.append(settings)
        if on_progress:
            on_progress('Indexando notas (3/3)…')
        return SyncStats(total_notes=12, total_chunks=34)

    monkeypatch.setattr(popup, 'sync_obsidian_rag_index', fake_sync)
    monkeypatch.setattr(popup, 'active_provider_label', lambda: 'OpenAI · gpt-6-luna')

    chat = _make_headless_chat_stub()
    chat.sync_obsidian_notes()
    assert _wait_stub(chat, lambda: not chat._syncing and chat.sync_btn.cget('state') == 'normal')

    assert len(sync_calls) == 1
    assert chat.status_lbl.cget('text') == 'Notas sincronizadas (12)'


# ---------------------------------------------------------------------------
# Real headless Tk rendering test (isolated subprocess to keep Tcl clean)
# ---------------------------------------------------------------------------

def test_quick_chat_window_real_tk_renders_markdown_inline_image_and_citations(tmp_path):
    vault_dir = tmp_path / 'ObsidianVault'
    vault_dir.mkdir()
    img_path = _make_png(tmp_path / '2026-12-17_poster.png', size=(1200, 800))

    script = textwrap.dedent(
        f"""
        import json
        from pathlib import Path
        import time
        import tkinter as tk

        from brain_scrap.config import AppSettings
        from brain_scrap.desktop import quick_chat_popup as popup
        from brain_scrap.quick_chat import QuickChatCitation, QuickChatImage, QuickChatResponse

        vault_dir = Path({str(vault_dir)!r})
        img_path = Path({str(img_path)!r})

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            print(json.dumps({{'skipped': str(exc)}}))
            raise SystemExit(0)

        root.withdraw()
        try:
            popup._configure_scrollbar_style(root)
            settings = AppSettings()
            settings.obsidian.vault_path = str(vault_dir)
            settings.desktop.quick_chat_obsidian_image_folder = 'Assets'
            popup.AppSettings.load = classmethod(lambda cls: settings)
            popup.active_provider_label = lambda: 'OpenAI · gpt-6-luna'
            popup.ask_quick_chat_rich = lambda msgs, **kw: QuickChatResponse(
                text='## Resultado\\nTexto com **negrito** e `pytest`.\\n- Item lista',
                citations=[
                    QuickChatCitation(
                        path='Projects/BrainScrap.md',
                        title='BrainScrap',
                        heading='Arquitetura',
                        obsidian_uri='obsidian://open?vault=ObsidianVault&file=Projects%2FBrainScrap',
                    )
                ],
                images=[
                    QuickChatImage(
                        path=str(img_path),
                        provider='openai',
                        model='gpt-image-1',
                        prompt='poster',
                        width=1200,
                        height=800,
                        fallback_used=False,
                    )
                ],
            )

            chat = popup.QuickChatWindow(root, listen_stdin=False)
            chat.input_box.insert('end', 'Teste Tk real')
            chat.send_message()

            deadline = time.monotonic() + 3.0
            while (chat._busy or not chat.last_reply) and time.monotonic() < deadline:
                root.update()
                time.sleep(0.02)
            root.update()

            panel = chat._embedded_widgets[0]
            btn_labels = []
            for child in panel.winfo_children():
                if isinstance(child, tk.Frame):
                    for btn in child.winfo_children():
                        if isinstance(btn, tk.Button):
                            btn_labels.append(btn.cget('text'))

            # Trigger Salvar no Obsidian button via real Tk widget
            for child in panel.winfo_children():
                if isinstance(child, tk.Frame):
                    for btn in child.winfo_children():
                        if isinstance(btn, tk.Button) and btn.cget('text') == 'Salvar no Obsidian':
                            btn.invoke()
            root.update()
            clipboard_val = root.clipboard_get()
            status_after_save = chat.status_lbl.cget('text')

            photo_w = chat._photo_refs[0].width()
            photo_h = chat._photo_refs[0].height()
            rendered_text = chat.chat_box.get('1.0', 'end-1c')
            tags_present = {{
                'ai_heading': bool(chat.chat_box.tag_ranges('ai_heading')),
                'ai_bold': bool(chat.chat_box.tag_ranges('ai_bold')),
                'ai_code': bool(chat.chat_box.tag_ranges('ai_code')),
                'ai_bullet': bool(chat.chat_box.tag_ranges('ai_bullet')),
                'citations': len(chat._citation_tags),
            }}

            chat.clear_chat()
            cleared = (len(chat._photo_refs) == 0 and len(chat._embedded_widgets) == 0 and len(chat._citation_tags) == 0)

            print(json.dumps({{
                'minsize': list(chat.window.minsize()),
                'photo_w': photo_w,
                'photo_h': photo_h,
                'btn_labels': btn_labels,
                'clipboard_val': clipboard_val,
                'status_after_save': status_after_save,
                'rendered_text': rendered_text,
                'tags_present': tags_present,
                'cleared': cleared,
            }}))
        finally:
            root.destroy()
        """
    )

    proc = subprocess.run(
        [sys.executable, '-c', script],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f'Tk subprocess failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}'
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    if 'skipped' in payload:
        pytest.skip(f"Tk display indisponível: {payload['skipped']}")

    assert payload['minsize'] == [popup.MIN_WINDOW_W, popup.MIN_WINDOW_H]
    assert payload['photo_w'] == popup.IMAGE_MAX_W
    assert payload['photo_h'] <= popup.IMAGE_MAX_H
    assert payload['btn_labels'] == ['Abrir', 'Pasta', 'Copiar', 'Salvar no Obsidian']
    assert payload['clipboard_val'].startswith('![[') and payload['clipboard_val'].endswith('.png]]')
    assert payload['status_after_save'] == 'Salvo no Obsidian (link copiado)'
    assert 'Notas consultadas:' in payload['rendered_text']
    assert 'BrainScrap › Arquitetura' in payload['rendered_text']
    assert '• Item lista' in payload['rendered_text']
    assert payload['tags_present'] == {
        'ai_heading': True,
        'ai_bold': True,
        'ai_code': True,
        'ai_bullet': True,
        'citations': 1,
    }
    assert payload['cleared'] is True

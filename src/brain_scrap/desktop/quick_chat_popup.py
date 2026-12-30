"""Floating dark-themed quick AI chat popup in a dedicated Tk process."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, ttk
from typing import Any, Callable

from PIL import Image, ImageGrab, ImageTk

from ..config import AppSettings
from ..image_gen import copy_image_to_clipboard_windows, save_image_to_obsidian
from ..speciality_privacy import POLICY_VERSION
from ..quick_chat import (
    MAX_INPUT_IMAGES_PER_MESSAGE,
    QuickChatCitation,
    QuickChatError,
    QuickChatImage,
    QuickChatResponse,
    active_provider_label,
    ask_quick_chat,
    ask_quick_chat_rich,
    encode_input_image,
    sync_obsidian_rag_index,
)

BG = '#18171f'
PANEL = '#22202b'
SURFACE = '#2b2836'
BORDER = '#433d57'
FG = '#f5f2fc'
MUTED = '#b4adc6'
ACCENT = '#8b5cf6'
ACCENT_HOVER = '#9f7aea'
ACCENT_SOFT = '#c7b3ff'
AI_LABEL = '#a9d6b7'
ERROR_FG = '#f2aeb8'
CODE_BG = '#312d40'
CODE_FG = '#e6dbff'
HEADING_FG = '#dfd3ff'

FONT = ('Segoe UI', 10)
CODE_FONT = ('Consolas', 9)
WINDOW_W = 640
WINDOW_H = 580
MIN_WINDOW_W = 480
MIN_WINDOW_H = 400
IMAGE_MAX_W = 460
IMAGE_MAX_H = 380
USER_IMAGE_MAX_W = 280
USER_IMAGE_MAX_H = 220
PENDING_THUMB_SIZE = 44
SUPPORTED_IMAGE_EXTENSIONS = frozenset({'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp'})

WELCOME_HINT = (
    'Pergunte qualquer coisa · consulta suas notas do Obsidian sob demanda, gera imagens e aceita Ctrl+V de imagens\n'
    'Enter envia · Shift+Enter quebra linha · Esc fecha'
)

_DEFAULT_ASK_QUICK_CHAT = ask_quick_chat
_DEFAULT_ASK_QUICK_CHAT_RICH = ask_quick_chat_rich

_INLINE_MD_RE = re.compile(r'`([^`\n]+)`|\*\*(?=\S)(.+?)(?<=\S)\*\*')
_HEADING_MD_RE = re.compile(r'^\s{0,3}(#{1,3})\s+(.+?)\s*#*\s*$')
_BULLET_MD_RE = re.compile(r'^(\s*)[-*]\s+(.+)$')
_FENCE_MD_RE = re.compile(r'^\s*```')


@dataclass(frozen=True)
class MarkdownLine:
    kind: str  # 'heading' | 'bullet' | 'paragraph' | 'code_block' | 'blank'
    segments: list[tuple[str, str]]
    indent: int = 0
    level: int = 0


def parse_inline_markdown_segments(text: str) -> list[tuple[str, str]]:
    """Parse lightweight inline markdown (**bold** and `code`) into (text, kind) segments."""
    if not text:
        return []
    segments: list[tuple[str, str]] = []
    cursor = 0
    for match in _INLINE_MD_RE.finditer(text):
        start, end = match.span()
        if start > cursor:
            segments.append((text[cursor:start], 'text'))
        if match.group(1) is not None:
            segments.append((match.group(1), 'code'))
        elif match.group(2) is not None:
            segments.append((match.group(2), 'bold'))
        cursor = end
    if cursor < len(text):
        segments.append((text[cursor:], 'text'))
    return segments


def parse_markdown_lines(text: str) -> list[MarkdownLine]:
    """Parse lightweight block/line markdown (headings, bullets, fenced code, inline bold/code)."""
    normalized = (text or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not normalized:
        return []
    result: list[MarkdownLine] = []
    in_code_block = False
    for line in normalized.split('\n'):
        if _FENCE_MD_RE.match(line):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            result.append(MarkdownLine(kind='code_block', segments=[(line, 'code')]))
            continue
        if not line.strip():
            result.append(MarkdownLine(kind='blank', segments=[]))
            continue
        heading_match = _HEADING_MD_RE.match(line)
        if heading_match:
            level = len(heading_match.group(1))
            heading_text = heading_match.group(2).strip()
            result.append(
                MarkdownLine(
                    kind='heading',
                    segments=parse_inline_markdown_segments(heading_text),
                    level=level,
                )
            )
            continue
        bullet_match = _BULLET_MD_RE.match(line)
        if bullet_match:
            indent = len(bullet_match.group(1)) // 2
            item_text = bullet_match.group(2).strip()
            result.append(
                MarkdownLine(
                    kind='bullet',
                    segments=parse_inline_markdown_segments(item_text),
                    indent=indent,
                )
            )
            continue
        result.append(
            MarkdownLine(
                kind='paragraph',
                segments=parse_inline_markdown_segments(line),
            )
        )
    return result


def format_image_caption(image: QuickChatImage) -> str:
    """Format a compact caption like 'openai · gpt-image-1 · 1024×1024 (fallback)'."""
    parts = [part for part in ((image.provider or '').strip(), (image.model or '').strip()) if part]
    if image.width > 0 and image.height > 0:
        parts.append(f'{image.width}×{image.height}')
    caption = ' · '.join(parts)
    if image.fallback_used:
        caption = f'{caption} (fallback)' if caption else '(fallback)'
    return caption


def format_citation_label(citation: QuickChatCitation) -> str:
    """Format a clickable Obsidian citation label with optional section heading and date."""
    title = (citation.title or '').strip()
    if not title:
        raw_path = (citation.path or '').replace('\\', '/').strip()
        title = Path(raw_path).stem or raw_path or 'Nota'
    heading = (citation.heading or '').strip()
    base = f'{title} › {heading}' if (heading and heading.casefold() != title.casefold()) else title
    modified_at = (getattr(citation, 'modified_at', '') or '').strip()
    if modified_at:
        return f'{base} ({modified_at})'
    return base


def grab_clipboard_images(
    *,
    grabber: Callable[[], Any] | None = None,
    max_images: int = MAX_INPUT_IMAGES_PER_MESSAGE,
) -> list[tuple[Image.Image, str]]:
    """Read image(s) from the Windows clipboard (screenshots, copied images, or Explorer image files)."""
    fn = grabber if grabber is not None else ImageGrab.grabclipboard
    try:
        clip = fn()
    except Exception:
        return []
    if clip is None:
        return []
    if isinstance(clip, Image.Image):
        try:
            clip.load()
            return [(clip.copy(), 'Imagem colada')]
        except Exception:
            return []
    if isinstance(clip, (list, tuple)):
        images: list[tuple[Image.Image, str]] = []
        for raw_item in clip:
            if len(images) >= max_images:
                break
            try:
                candidate = Path(str(raw_item))
            except Exception:
                continue
            if candidate.suffix.lower() not in SUPPORTED_IMAGE_EXTENSIONS or not candidate.is_file():
                continue
            try:
                with Image.open(candidate) as opened:
                    opened.load()
                    images.append((opened.copy(), candidate.name))
            except Exception:
                continue
        return images
    return []


def resize_image_for_chat(
    img: Image.Image,
    *,
    max_width: int = IMAGE_MAX_W,
    max_height: int = IMAGE_MAX_H,
) -> Image.Image:
    """Proportionally resize a PIL image to fit inside the chat box while preserving aspect ratio."""
    width, height = img.size
    if width <= 0 or height <= 0:
        return img.copy()
    if width <= max_width and height <= max_height:
        return img.copy()
    scale = min(max_width / width, max_height / height)
    new_w = max(1, int(round(width * scale)))
    new_h = max(1, int(round(height * scale)))
    return img.resize((new_w, new_h), Image.Resampling.LANCZOS)


def open_image_file(
    image_path: Path | str,
    *,
    opener: Callable[[str], object] | None = None,
) -> Path:
    """Open an image file with the default OS viewer."""
    path = Path(image_path)
    if not path.is_file():
        raise FileNotFoundError(f'Imagem não encontrada: {path}')
    launch = opener if opener is not None else getattr(os, 'startfile', None)
    if launch is None:
        raise OSError('Abrir arquivo só é suportado no Windows.')
    launch(str(path))
    return path


def reveal_in_explorer(
    image_path: Path | str,
    *,
    popen: Callable[..., object] | None = None,
) -> list[str]:
    """Open Windows Explorer with the target image selected."""
    path = Path(image_path)
    cmd = ['explorer', '/select,', str(path)]
    launcher = popen if popen is not None else subprocess.Popen
    launcher(cmd)
    return cmd


def copy_image_file_to_clipboard(
    image_path: Path | str,
    *,
    copier: Callable[[Path], None] | None = None,
) -> Path:
    """Copy a generated image file to the Windows clipboard."""
    path = Path(image_path)
    fn = copier if copier is not None else copy_image_to_clipboard_windows
    fn(path)
    return path


def save_image_file_to_obsidian(
    image_path: Path | str,
    *,
    settings: AppSettings | None = None,
    saver: Callable[..., tuple[Path, str]] | None = None,
) -> tuple[Path, str]:
    """Save a generated image into the configured Obsidian vault image folder."""
    cfg = settings if settings is not None else AppSettings.load()
    raw_vault = (cfg.obsidian.vault_path or '').strip()
    if not raw_vault:
        raise ValueError('Pasta do vault do Obsidian não configurada.')
    folder = cfg.desktop.quick_chat_obsidian_image_folder
    fn = saver if saver is not None else save_image_to_obsidian
    return fn(Path(image_path), Path(raw_vault), folder=folder)


def open_obsidian_citation(
    citation: QuickChatCitation,
    *,
    vault_path: str | Path | None = None,
    opener: Callable[[str], object] | None = None,
) -> str:
    """Open an Obsidian citation via obsidian:// URI, falling back to the local .md file."""
    launch = opener if opener is not None else getattr(os, 'startfile', None)
    if launch is None:
        raise OSError('Abrir nota do Obsidian só é suportado no Windows.')
    uri = (citation.obsidian_uri or '').strip()
    if uri:
        launch(uri)
        return uri
    raw_path = (citation.path or '').strip()
    if not raw_path:
        raise ValueError('Caminho da nota do Obsidian indisponível.')
    candidate = Path(raw_path)
    if not candidate.is_absolute() and vault_path:
        candidate = Path(vault_path) / candidate
    target = str(candidate)
    launch(target)
    return target


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ('cbSize', wintypes.DWORD),
        ('rcMonitor', wintypes.RECT),
        ('rcWork', wintypes.RECT),
        ('dwFlags', wintypes.DWORD),
    ]


def _cursor_monitor_rect(window):
    """Return (left, top, right, bottom) of the work area for the monitor under the cursor."""
    if os.name == 'nt':
        try:
            user32 = ctypes.windll.user32
            point = wintypes.POINT()
            if user32.GetCursorPos(ctypes.byref(point)):
                user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
                user32.MonitorFromPoint.restype = wintypes.HMONITOR
                monitor = user32.MonitorFromPoint(point, 2)  # MONITOR_DEFAULTTONEAREST
                if monitor:
                    info = _MonitorInfo()
                    info.cbSize = ctypes.sizeof(_MonitorInfo)
                    if user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                        rc = info.rcWork
                        return rc.left, rc.top, rc.right, rc.bottom
        except Exception:
            pass
    return 0, 0, window.winfo_screenwidth(), window.winfo_screenheight()


def place_on_cursor_monitor(window, width=WINDOW_W, height=WINDOW_H):
    left, top, right, bottom = _cursor_monitor_rect(window)
    x = left + max(0, (right - left - width) // 2)
    y = top + max(0, (bottom - top - height) // 3)
    x = max(left + 8, min(x, right - width - 8))
    y = max(top + 8, min(y, bottom - height - 8))
    window.geometry(f'{width}x{height}+{x}+{y}')


def _user32():
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetParent.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.SetActiveWindow.argtypes = [wintypes.HWND]
    user32.SetActiveWindow.restype = wintypes.HWND
    return user32


def _native_hwnd(window):
    raw_id = window.winfo_id()
    if os.name != 'nt':
        return raw_id
    user32 = _user32()
    hwnd = user32.GetAncestor(wintypes.HWND(raw_id), 2)  # GA_ROOT = 2
    if not hwnd:
        hwnd = user32.GetParent(wintypes.HWND(raw_id))
    return int(hwnd) if hwnd else raw_id


def _apply_dark_title_bar(window):
    """Enable native Windows 10/11 dark title bar via DWM."""
    if os.name != 'nt':
        return
    try:
        window.update_idletasks()
        hwnd = _native_hwnd(window)
        dwmapi = ctypes.WinDLL('dwmapi', use_last_error=True)
        dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        value = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win11 / Win10)
            dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                wintypes.DWORD(attr),
                ctypes.byref(value),
                ctypes.sizeof(value),
            )
    except Exception:
        pass


def _force_foreground(window):
    """Ensure Windows grants real keyboard activation to a background-spawned Tk window."""
    if os.name != 'nt':
        return
    try:
        window.update_idletasks()
        user32 = _user32()
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        hwnd = wintypes.HWND(_native_hwnd(window))
        fg_hwnd = user32.GetForegroundWindow()
        if fg_hwnd and int(fg_hwnd) == int(hwnd.value):
            return
        pid = wintypes.DWORD(0)
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(pid)) if fg_hwnd else 0
        cur_tid = kernel32.GetCurrentThreadId()
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
        try:
            user32.ShowWindow(hwnd, 9 if window.state() == 'iconic' else 5)  # SW_RESTORE / SW_SHOW
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SetActiveWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(fg_tid, cur_tid, False)
    except Exception:
        pass


def _flat_button(parent, text, command, *, primary=False, padx=10, pady=4, font_size=9, bg=None):
    base_bg = bg if bg is not None else (ACCENT if primary else SURFACE)
    active_bg = ACCENT_HOVER if primary else BORDER
    return tk.Button(
        parent,
        text=text,
        command=command,
        cursor='hand2',
        relief='flat',
        bd=0,
        font=('Segoe UI', font_size, 'bold' if primary else 'normal'),
        padx=padx,
        pady=pady,
        fg='#ffffff' if primary else FG,
        bg=base_bg,
        activeforeground='#ffffff' if primary else FG,
        activebackground=active_bg,
        disabledforeground='#7b748f',
    )


def _configure_scrollbar_style(root):
    style = ttk.Style(root)
    try:
        style.theme_use('clam')
    except tk.TclError:
        pass
    style.configure(
        'QuickChat.Vertical.TScrollbar',
        background=SURFACE,
        troughcolor=PANEL,
        bordercolor=PANEL,
        arrowcolor=MUTED,
        lightcolor=SURFACE,
        darkcolor=SURFACE,
        gripcount=0,
    )
    style.map('QuickChat.Vertical.TScrollbar', background=[('active', BORDER)])


class QuickChatWindow:
    def __init__(self, root, *, listen_stdin=True):
        self.root = root
        self.history: list[dict[str, str]] = []
        self.last_reply = ''
        self.generation = 0
        self._busy = False
        self._syncing = False
        self._showing_hint = True
        self._photo_refs: list[ImageTk.PhotoImage] = []
        self._embedded_widgets: list[tk.Widget] = []
        self._citation_tags: list[str] = []
        self._citation_counter = 0
        self._pending_images: list[dict[str, Any]] = []
        self._pending_thumb_refs: list[ImageTk.PhotoImage] = []
        self._ui_thread = threading.current_thread()
        self._ui_callbacks: queue.SimpleQueue = queue.SimpleQueue()
        self.commands: queue.SimpleQueue = queue.SimpleQueue()
        self.results: queue.SimpleQueue = queue.SimpleQueue()
        self._copy_reset_after = None
        self._status_reset_after = None
        self._focus_after = None
        self._poll_after = None

        self.window = win = tk.Toplevel(root, bg=BG)
        win.withdraw()
        win.title('Brain-Scrap · Chat rápido IA')
        win.resizable(True, True)
        win.minsize(MIN_WINDOW_W, MIN_WINDOW_H)
        win.attributes('-topmost', True)
        win.protocol('WM_DELETE_WINDOW', self.hide)
        win.bind('<Escape>', lambda _e: self.hide())
        win.bind('<F10>', lambda _e: 'break')
        win.bind('<KeyRelease-F10>', lambda _e: 'break')
        win.bind('<Destroy>', self._on_window_destroy)

        shell = tk.Frame(win, bg=BG)
        shell.pack(fill='both', expand=True)
        shell.columnconfigure(0, weight=1)
        shell.rowconfigure(2, weight=1)

        # Toolbar header
        header = tk.Frame(shell, bg=BG, padx=14, pady=10)
        header.grid(row=0, column=0, sticky='ew')
        title_box = tk.Frame(header, bg=BG)
        title_box.pack(side='left', fill='x', expand=True)
        tk.Label(title_box, text='Chat rápido · IA', fg=FG, bg=BG, font=('Segoe UI', 11, 'bold'), anchor='w').pack(fill='x')
        self.status_lbl = tk.Label(title_box, text='Pronto', fg=ACCENT_SOFT, bg=BG, font=('Segoe UI', 8), anchor='w')
        self.status_lbl.pack(fill='x')

        actions = tk.Frame(header, bg=BG)
        actions.pack(side='right')
        self.copy_btn = _flat_button(actions, 'Copiar', self.copy_last_reply, padx=9, pady=3)
        self.copy_btn.configure(state='disabled')
        self.copy_btn.pack(side='left', padx=(0, 6))
        self.sync_btn = _flat_button(actions, 'Notas', self.sync_obsidian_notes, padx=9, pady=3)
        self.sync_btn.pack(side='left', padx=(0, 6))
        self.clear_btn = _flat_button(actions, 'Limpar', self.clear_chat, padx=9, pady=3)
        self.clear_btn.pack(side='left')

        # Divider
        tk.Frame(shell, bg=BORDER, height=1).grid(row=1, column=0, sticky='ew')

        # Conversation area
        chat_wrap = tk.Frame(shell, bg=PANEL)
        chat_wrap.grid(row=2, column=0, sticky='nsew', padx=12, pady=(10, 8))
        self.chat_box = tk.Text(
            chat_wrap,
            width=10,
            height=4,
            wrap='word',
            bg=PANEL,
            fg=FG,
            font=FONT,
            relief='flat',
            bd=0,
            padx=12,
            pady=10,
            state='disabled',
            cursor='arrow',
            takefocus=False,
            selectbackground='#4c387a',
            selectforeground=FG,
        )
        scrollbar = ttk.Scrollbar(chat_wrap, orient='vertical', command=self.chat_box.yview, style='QuickChat.Vertical.TScrollbar')
        self.chat_box.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        self.chat_box.pack(side='left', fill='both', expand=True)

        self.chat_box.tag_configure('hint', foreground=MUTED, font=('Segoe UI', 9, 'italic'), spacing1=6, spacing2=3)
        self.chat_box.tag_configure('user_label', foreground=ACCENT_SOFT, font=('Segoe UI', 9, 'bold'), spacing1=8)
        self.chat_box.tag_configure('user_body', foreground=FG, font=FONT, lmargin1=4, lmargin2=4, spacing3=6)
        self.chat_box.tag_configure('ai_label', foreground=AI_LABEL, font=('Segoe UI', 9, 'bold'), spacing1=8)
        self.chat_box.tag_configure('ai_body', foreground=FG, font=FONT, lmargin1=4, lmargin2=4, spacing2=2, spacing3=4)
        self.chat_box.tag_configure('ai_heading', foreground=HEADING_FG, font=('Segoe UI', 10, 'bold'), lmargin1=4, lmargin2=4, spacing1=6, spacing3=3)
        self.chat_box.tag_configure('ai_bullet', foreground=FG, font=FONT, lmargin1=14, lmargin2=24, spacing2=2, spacing3=3)
        self.chat_box.tag_configure('ai_code_block', foreground=CODE_FG, background=CODE_BG, font=CODE_FONT, lmargin1=10, lmargin2=10, spacing1=2, spacing3=2)
        self.chat_box.tag_configure('ai_bold', font=('Segoe UI', 10, 'bold'))
        self.chat_box.tag_configure('ai_code', font=CODE_FONT, background=CODE_BG, foreground=CODE_FG)
        self.chat_box.tag_configure('citations_header', foreground=MUTED, font=('Segoe UI', 8, 'bold'), lmargin1=4, lmargin2=4, spacing1=6, spacing3=2)
        self.chat_box.tag_configure('citations_bullet', foreground=MUTED, font=('Segoe UI', 9), lmargin1=10, lmargin2=18)
        self.chat_box.tag_configure('error', foreground=ERROR_FG, font=('Segoe UI', 9), lmargin1=4, lmargin2=4, spacing1=4, spacing3=6)

        self.chat_box.tag_raise('ai_bold')
        self.chat_box.tag_raise('ai_code')

        self._render_empty_hint()

        # Footer input area
        footer = tk.Frame(shell, bg=BG, padx=12, pady=10)
        footer.grid(row=3, column=0, sticky='ew')
        footer.columnconfigure(0, weight=1)

        self._pending_bar = tk.Frame(footer, bg=BG)
        self._pending_bar.grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, 6))
        self._pending_bar.grid_remove()

        self.input_box = tk.Text(
            footer,
            width=10,
            height=3,
            wrap='word',
            bg=SURFACE,
            fg=FG,
            font=FONT,
            relief='flat',
            bd=0,
            padx=10,
            pady=8,
            state='normal',
            takefocus=True,
            insertbackground=FG,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT_SOFT,
        )
        self.input_box.grid(row=1, column=0, sticky='ew', padx=(0, 8))

        btn_col = tk.Frame(footer, bg=BG)
        btn_col.grid(row=1, column=1, sticky='se')
        self.attach_btn = _flat_button(btn_col, 'Imagem', self._on_pick_image_file, padx=10, pady=3, font_size=8)
        self.attach_btn.pack(fill='x', pady=(0, 4))
        self.send_btn = _flat_button(btn_col, 'Enviar', self.send_message, primary=True, padx=14, pady=8)
        self.send_btn.pack(fill='x')

        self.input_box.bind('<Button-1>', self._on_input_click)
        self.input_box.bind('<F10>', lambda _e: 'break')
        self.input_box.bind('<KeyRelease-F10>', lambda _e: 'break')
        self.input_box.bind('<Return>', self._on_return)
        self.input_box.bind('<Control-Return>', self._on_ctrl_return)
        self.input_box.bind('<Control-v>', self._on_paste)
        self.input_box.bind('<Control-V>', self._on_paste)
        self.input_box.bind('<Shift-Insert>', self._on_paste)
        self.input_box.bind('<Escape>', lambda _e: self.hide() or 'break')
        win.bind('<Control-v>', self._on_window_paste)
        win.bind('<Control-V>', self._on_window_paste)

        if listen_stdin:
            threading.Thread(target=self._read_stdin, daemon=True, name='quick-chat-stdin').start()
        self._poll_after = self.root.after(30, self._poll)

    def _on_window_destroy(self, event) -> None:
        if event.widget is not self.window:
            return
        self._cancel_status_reset()
        for owner, attr in (
            (self.root, '_poll_after'),
            (self.window, '_copy_reset_after'),
            (self.window, '_focus_after'),
        ):
            timer_id = getattr(self, attr, None)
            if timer_id is not None:
                try:
                    owner.after_cancel(timer_id)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        self._photo_refs.clear()
        self._pending_images.clear()
        self._pending_thumb_refs.clear()
        self._embedded_widgets.clear()
        self._citation_tags.clear()

    @property
    def busy(self) -> bool:
        return self._busy

    @busy.setter
    def busy(self, value: bool) -> None:
        self._busy = bool(value)

    def _run_on_ui(self, callback: Callable[[], None]) -> None:
        if threading.current_thread() is self._ui_thread:
            try:
                self.root.after(0, callback)
            except (tk.TclError, RuntimeError):
                pass
            return
        self._ui_callbacks.put(callback)

    def _drain_ui_callbacks(self) -> None:
        while not self._ui_callbacks.empty():
            cb = self._ui_callbacks.get()
            try:
                cb()
            except tk.TclError:
                pass

    def _read_stdin(self):
        try:
            for line in sys.stdin.buffer:
                cmd = line.decode('utf-8', errors='ignore').strip().lower()
                if cmd:
                    self.commands.put(cmd)
        except Exception:
            pass
        self.commands.put('stop')

    def _provider_label(self) -> str:
        try:
            return active_provider_label() or ''
        except Exception:
            return ''

    def _cancel_status_reset(self) -> None:
        if self._status_reset_after is not None:
            try:
                self.root.after_cancel(self._status_reset_after)
            except tk.TclError:
                pass
            self._status_reset_after = None

    def _set_status(self, state_text: str) -> None:
        self._cancel_status_reset()
        label = self._provider_label() if state_text == 'Pronto' else ''
        full = f'{state_text} · {label}' if label else state_text
        try:
            self.status_lbl.configure(text=full)
        except tk.TclError:
            pass

    def _flash_status(self, message: str, duration_ms: int = 2400) -> None:
        self._cancel_status_reset()
        try:
            self.status_lbl.configure(text=message)
            self._status_reset_after = self.root.after(duration_ms, self._restore_idle_status)
        except tk.TclError:
            self._status_reset_after = None

    def _restore_idle_status(self) -> None:
        self._status_reset_after = None
        if not self._busy and not self._syncing:
            self._set_status('Pronto')

    def _on_live_status(self, gen: int, message: str) -> None:
        if self._busy and gen == self.generation:
            self._set_status(message)

    def _clear_chat_attachments(self) -> None:
        self._photo_refs.clear()
        for widget in self._embedded_widgets:
            try:
                widget.destroy()
            except tk.TclError:
                pass
        self._embedded_widgets.clear()
        if self._citation_tags:
            try:
                self.chat_box.tag_delete(*self._citation_tags)
            except tk.TclError:
                pass
            self._citation_tags.clear()
        self._citation_counter = 0

    def _render_empty_hint(self):
        self.chat_box.configure(state='normal')
        self.chat_box.delete('1.0', 'end')
        self.chat_box.insert('end', WELCOME_HINT, 'hint')
        self.chat_box.configure(state='disabled')
        self._showing_hint = True

    def _prepare_chat_append(self) -> None:
        current = self.chat_box.get('1.0', 'end-1c')
        if self._showing_hint or current == WELCOME_HINT:
            self.chat_box.delete('1.0', 'end')
            self._showing_hint = False
        elif current:
            self.chat_box.insert('end', '\n')

    def _append_message(self, label, text, label_tag, body_tag):
        self.chat_box.configure(state='normal')
        self._prepare_chat_append()
        if label:
            self.chat_box.insert('end', label + '\n', label_tag)
        self.chat_box.insert('end', text.strip() + '\n', body_tag)
        self.chat_box.configure(state='disabled')
        self.chat_box.see('end')

    def _append_user_message(self, text: str, attached_images: list[dict[str, Any]]) -> None:
        self.chat_box.configure(state='normal')
        self._prepare_chat_append()
        self.chat_box.insert('end', 'Você\n', ('user_label',))
        if text.strip():
            self.chat_box.insert('end', text.strip() + '\n', ('user_body',))
        for item in attached_images:
            pil_img = item.get('pil_image')
            if isinstance(pil_img, Image.Image):
                try:
                    preview = resize_image_for_chat(pil_img, max_width=USER_IMAGE_MAX_W, max_height=USER_IMAGE_MAX_H)
                    photo = ImageTk.PhotoImage(preview, master=self.root)
                    self._photo_refs.append(photo)
                    self.chat_box.image_create('end', image=photo, padx=4, pady=4)
                    self.chat_box.insert('end', '\n', ('user_body',))
                    continue
                except Exception:
                    pass
            name = item.get('name') or 'Imagem anexada'
            self.chat_box.insert('end', f'[{name}]\n', ('user_body',))
        self.chat_box.configure(state='disabled')
        self.chat_box.see('end')

    def _refresh_pending_bar(self) -> None:
        pending_bar = getattr(self, '_pending_bar', None)
        if pending_bar is None:
            return
        self._pending_thumb_refs.clear()
        if hasattr(pending_bar, 'winfo_children'):
            for child in list(pending_bar.winfo_children()):
                try:
                    child.destroy()
                except tk.TclError:
                    pass
        if not self._pending_images:
            if hasattr(pending_bar, 'grid_remove'):
                try:
                    pending_bar.grid_remove()
                except tk.TclError:
                    pass
            return

        if hasattr(pending_bar, 'grid'):
            try:
                pending_bar.grid()
            except tk.TclError:
                pass
        if not isinstance(pending_bar, tk.Widget):
            return

        for idx, item in enumerate(self._pending_images):
            chip = tk.Frame(
                pending_bar,
                bg=SURFACE,
                highlightthickness=1,
                highlightbackground=BORDER,
                padx=5,
                pady=4,
            )
            chip.pack(side='left', padx=(0, 6))

            pil_img = item.get('pil_image')
            if isinstance(pil_img, Image.Image):
                try:
                    thumb = resize_image_for_chat(pil_img, max_width=PENDING_THUMB_SIZE, max_height=PENDING_THUMB_SIZE)
                    photo = ImageTk.PhotoImage(thumb, master=self.root)
                    self._pending_thumb_refs.append(photo)
                    tk.Label(chip, image=photo, bg=SURFACE, bd=0).pack(side='left', padx=(0, 6))
                except Exception:
                    pass

            meta = tk.Frame(chip, bg=SURFACE)
            meta.pack(side='left', padx=(0, 4))
            short_name = str(item.get('name') or 'Imagem')
            if len(short_name) > 18:
                short_name = short_name[:15] + '…'
            tk.Label(meta, text=short_name, fg=FG, bg=SURFACE, font=('Segoe UI', 8, 'bold'), anchor='w').pack(fill='x')
            dims = f"{item.get('width', 0)}×{item.get('height', 0)}"
            tk.Label(meta, text=dims, fg=MUTED, bg=SURFACE, font=('Segoe UI', 7), anchor='w').pack(fill='x')

            rm_btn = _flat_button(
                chip,
                '×',
                lambda i=idx: self._remove_pending_image(i),
                padx=5,
                pady=0,
                font_size=8,
                bg=PANEL,
            )
            rm_btn.pack(side='left', anchor='n')

    def _add_pending_images(self, items: list[tuple[Image.Image, str]]) -> int:
        added = 0
        for pil_img, name in items:
            if len(self._pending_images) >= MAX_INPUT_IMAGES_PER_MESSAGE:
                self._flash_status(f'Máximo de {MAX_INPUT_IMAGES_PER_MESSAGE} imagens por mensagem.')
                break
            try:
                payload = encode_input_image(pil_img, name=name)
            except Exception as exc:
                self._flash_status(f'Não foi possível anexar imagem: {exc}')
                continue
            self._pending_images.append({
                'payload': payload,
                'pil_image': pil_img.copy(),
                'name': name or 'Imagem colada',
                'width': payload.get('width', pil_img.width),
                'height': payload.get('height', pil_img.height),
            })
            added += 1
        if added:
            self._refresh_pending_bar()
            total = len(self._pending_images)
            label = f'Imagem anexada ({total})' if total == 1 else f'{total} imagens anexadas'
            if not self._busy and not self._syncing:
                self._flash_status(label, duration_ms=2000)
        return added

    def _remove_pending_image(self, index: int) -> None:
        if 0 <= index < len(self._pending_images):
            self._pending_images.pop(index)
            self._refresh_pending_bar()

    def _clear_pending_images(self) -> None:
        self._pending_images.clear()
        self._refresh_pending_bar()

    def _on_paste(self, _event=None):
        images = grab_clipboard_images()
        if not images:
            return None
        self._add_pending_images(images)
        return 'break'

    def _on_window_paste(self, event=None):
        if event is not None and getattr(event, 'widget', None) is self.input_box:
            return None
        return self._on_paste(event)

    def _on_pick_image_file(self) -> None:
        if self._busy:
            return
        try:
            paths = filedialog.askopenfilenames(
                parent=self.window,
                title='Selecionar imagem para o chat',
                filetypes=[
                    ('Imagens', '*.png *.jpg *.jpeg *.webp *.gif *.bmp'),
                    ('Todos os arquivos', '*.*'),
                ],
            )
        except Exception:
            return
        if not paths:
            return
        loaded: list[tuple[Image.Image, str]] = []
        for raw in paths:
            try:
                candidate = Path(raw)
                with Image.open(candidate) as opened:
                    opened.load()
                    loaded.append((opened.copy(), candidate.name))
            except Exception:
                continue
        if loaded:
            self._add_pending_images(loaded)
        try:
            self.input_box.focus_set()
        except tk.TclError:
            pass

    def _insert_markdown_text(self, text: str) -> None:
        lines = parse_markdown_lines(text)
        if not lines:
            cleaned = (text or '').strip()
            if cleaned:
                self.chat_box.insert('end', cleaned + '\n', ('ai_body',))
            return

        for line in lines:
            if line.kind == 'blank':
                self.chat_box.insert('end', '\n', ('ai_body',))
                continue
            if line.kind == 'code_block':
                code_text = line.segments[0][0] if line.segments else ''
                self.chat_box.insert('end', code_text + '\n', ('ai_code_block',))
                continue

            if line.kind == 'heading':
                base_tag = 'ai_heading'
            elif line.kind == 'bullet':
                base_tag = 'ai_bullet'
                prefix = ('  ' * line.indent) + '• '
                self.chat_box.insert('end', prefix, (base_tag,))
            else:
                base_tag = 'ai_body'

            for seg_text, seg_kind in line.segments:
                if seg_kind == 'bold':
                    tags = (base_tag, 'ai_bold')
                elif seg_kind == 'code':
                    tags = (base_tag, 'ai_code')
                else:
                    tags = (base_tag,)
                self.chat_box.insert('end', seg_text, tags)
            self.chat_box.insert('end', '\n', (base_tag,))

    def _render_image_block(self, image: QuickChatImage) -> None:
        img_path = Path(image.path)
        try:
            with Image.open(img_path) as opened:
                opened.load()
                preview = resize_image_for_chat(opened, max_width=IMAGE_MAX_W, max_height=IMAGE_MAX_H)
            photo = ImageTk.PhotoImage(preview, master=self.root)
        except Exception:
            self.chat_box.insert('end', f'[Não foi possível carregar a imagem: {img_path.name}]\n', ('error',))
            return

        self._photo_refs.append(photo)
        self.chat_box.insert('end', '\n', ('ai_body',))
        self.chat_box.image_create('end', image=photo, padx=4, pady=4)
        self.chat_box.insert('end', '\n', ('ai_body',))

        panel = tk.Frame(
            self.chat_box,
            bg=SURFACE,
            highlightthickness=1,
            highlightbackground=BORDER,
            padx=8,
            pady=6,
        )
        caption_text = format_image_caption(image)
        if caption_text:
            tk.Label(
                panel,
                text=caption_text,
                fg=MUTED,
                bg=SURFACE,
                font=('Segoe UI', 8),
                anchor='w',
            ).pack(fill='x', pady=(0, 5))

        btn_row = tk.Frame(panel, bg=SURFACE)
        btn_row.pack(fill='x')

        open_btn = _flat_button(
            btn_row,
            'Abrir',
            lambda p=img_path: self._on_open_image(p),
            padx=8,
            pady=2,
            font_size=8,
            bg=PANEL,
        )
        open_btn.pack(side='left', padx=(0, 5))

        folder_btn = _flat_button(
            btn_row,
            'Pasta',
            lambda p=img_path: self._on_reveal_image(p),
            padx=8,
            pady=2,
            font_size=8,
            bg=PANEL,
        )
        folder_btn.pack(side='left', padx=(0, 5))

        copy_img_btn = _flat_button(
            btn_row,
            'Copiar',
            lambda: None,
            padx=8,
            pady=2,
            font_size=8,
            bg=PANEL,
        )
        copy_img_btn.configure(command=lambda p=img_path, b=copy_img_btn: self._on_copy_image(p, b))
        copy_img_btn.pack(side='left', padx=(0, 5))

        obsidian_btn = _flat_button(
            btn_row,
            'Salvar no Obsidian',
            lambda: None,
            padx=8,
            pady=2,
            font_size=8,
            bg=PANEL,
        )
        obsidian_btn.configure(command=lambda p=img_path, b=obsidian_btn: self._on_save_image_to_obsidian(p, b))
        obsidian_btn.pack(side='left')

        self._embedded_widgets.append(panel)
        self.chat_box.window_create('end', window=panel, padx=4, pady=4)
        self.chat_box.insert('end', '\n', ('ai_body',))

    def _render_citations_block(self, citations: list[QuickChatCitation]) -> None:
        if not citations:
            return
        self.chat_box.insert('end', 'Notas consultadas:\n', ('citations_header',))
        for citation in citations:
            tag_name = f'citation_link_{self._citation_counter}'
            self._citation_counter += 1
            self._citation_tags.append(tag_name)
            self.chat_box.tag_configure(
                tag_name,
                foreground=ACCENT_SOFT,
                underline=True,
                font=('Segoe UI', 9),
                spacing3=2,
            )
            self.chat_box.tag_bind(tag_name, '<Button-1>', lambda _e, c=citation: self._on_citation_click(c))
            self.chat_box.tag_bind(tag_name, '<Enter>', lambda _e: self.chat_box.configure(cursor='hand2'))
            self.chat_box.tag_bind(tag_name, '<Leave>', lambda _e: self.chat_box.configure(cursor='arrow'))

            self.chat_box.insert('end', '• ', ('citations_bullet',))
            self.chat_box.insert('end', format_citation_label(citation), ('citations_bullet', tag_name))
            self.chat_box.insert('end', '\n', ('citations_bullet',))

    def _render_ai_response(self, response: QuickChatResponse) -> None:
        self.chat_box.configure(state='normal')
        self._prepare_chat_append()
        self.chat_box.insert('end', 'IA\n', ('ai_label',))
        if response.text:
            self._insert_markdown_text(response.text)
        for image in response.images:
            self._render_image_block(image)
        if response.citations:
            self._render_citations_block(response.citations)
        self.chat_box.configure(state='disabled')
        self.chat_box.see('end')

    def _flash_button_label(self, button: tk.Button, temp_text: str, restore_text: str, duration_ms: int = 1800) -> None:
        try:
            button.configure(text=temp_text)
        except tk.TclError:
            return

        def _reset() -> None:
            try:
                if button.winfo_exists():
                    button.configure(text=restore_text)
            except tk.TclError:
                pass

        try:
            self.root.after(duration_ms, _reset)
        except tk.TclError:
            pass

    def _on_open_image(self, image_path: Path) -> None:
        try:
            open_image_file(image_path)
        except Exception as exc:
            self._flash_status(f'Não foi possível abrir a imagem: {exc}')

    def _on_reveal_image(self, image_path: Path) -> None:
        try:
            reveal_in_explorer(image_path)
        except Exception as exc:
            self._flash_status(f'Não foi possível abrir a pasta: {exc}')

    def _on_copy_image(self, image_path: Path, button: tk.Button) -> None:
        try:
            copy_image_file_to_clipboard(image_path)
            self._flash_button_label(button, 'Copiado!', 'Copiar')
            if not self._busy and not self._syncing:
                self._flash_status('Copiado!')
        except Exception as exc:
            self._flash_status(f'Erro ao copiar imagem: {exc}')

    def _on_save_image_to_obsidian(self, image_path: Path, button: tk.Button) -> None:
        try:
            settings = AppSettings.load()
            _saved_path, wiki_embed = save_image_file_to_obsidian(image_path, settings=settings)
            self.root.clipboard_clear()
            self.root.clipboard_append(wiki_embed)
            self._flash_button_label(button, 'Salvo ✓', 'Salvar no Obsidian', duration_ms=2200)
            if not self._busy and not self._syncing:
                self._flash_status('Salvo no Obsidian (link copiado)', duration_ms=2800)
        except Exception as exc:
            self._flash_status(f'Erro ao salvar no Obsidian: {exc}')

    def _on_citation_click(self, citation: QuickChatCitation) -> None:
        try:
            settings = AppSettings.load()
            open_obsidian_citation(citation, vault_path=settings.obsidian.vault_path)
        except Exception as exc:
            self._flash_status(f'Não foi possível abrir nota: {exc}')

    def sync_obsidian_notes(self) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            self.sync_btn.configure(state='disabled', text='Sincronizando…')
        except tk.TclError:
            pass
        if not self._busy:
            self._set_status('Sincronizando notas do Obsidian…')

        def on_progress(message: str) -> None:
            clean = (message or '').strip()
            if clean:
                self._run_on_ui(lambda msg=clean: (not self._busy) and self._set_status(msg))

        def worker() -> None:
            summary_msg = 'Notas sincronizadas'
            try:
                settings = AppSettings.load()
                stats = sync_obsidian_rag_index(settings=settings, on_progress=on_progress)
                total = getattr(stats, 'total_notes', 0)
                summary_msg = f'Notas sincronizadas ({total})'
            except QuickChatError as exc:
                summary_msg = str(exc)
            except Exception:
                summary_msg = 'Falha ao sincronizar notas do Obsidian.'
            finally:
                def _finish(msg: str = summary_msg) -> None:
                    self._syncing = False
                    try:
                        self.sync_btn.configure(state='normal', text='Notas')
                    except tk.TclError:
                        pass
                    if not self._busy:
                        self._flash_status(msg, duration_ms=2600)

                self._run_on_ui(_finish)

        threading.Thread(target=worker, daemon=True, name='quick-chat-rag-sync').start()

    def _on_input_click(self, _event):
        _force_foreground(self.window)
        self.input_box.focus_set()

    def _focus_input(self):
        self._focus_after = None
        if self.window.state() != 'withdrawn':
            _force_foreground(self.window)
            self.window.focus_force()
            self.input_box.configure(state='normal')
            self.input_box.focus_set()

    def show(self):
        if not self._busy and not self._syncing:
            self._set_status('Pronto')
        if self.window.state() == 'withdrawn':
            place_on_cursor_monitor(self.window, WINDOW_W, WINDOW_H)
        self.window.deiconify()
        _apply_dark_title_bar(self.window)
        self.window.lift()
        self.window.attributes('-topmost', True)
        self._focus_input()
        if self._focus_after:
            self.window.after_cancel(self._focus_after)
        self._focus_after = self.window.after(60, self._focus_input)

    def hide(self):
        if self._focus_after:
            self.window.after_cancel(self._focus_after)
            self._focus_after = None
        self.window.withdraw()

    def clear_chat(self):
        self.generation += 1
        self._busy = False
        self.history.clear()
        self.last_reply = ''
        self._clear_chat_attachments()
        self._clear_pending_images()
        self.copy_btn.configure(state='disabled', text='Copiar')
        self.send_btn.configure(state='normal', text='Enviar')
        self._render_empty_hint()
        if not self._syncing:
            self._set_status('Pronto')
        self.input_box.focus_set()

    def copy_last_reply(self):
        if not self.last_reply:
            return
        self.window.clipboard_clear()
        self.window.clipboard_append(self.last_reply)
        self.copy_btn.configure(text='Copiado ✓')
        if self._copy_reset_after:
            self.window.after_cancel(self._copy_reset_after)
        self._copy_reset_after = self.window.after(1800, lambda: self.copy_btn.configure(text='Copiar'))

    def _on_return(self, event):
        if event.state & 0x0001:  # Shift pressed -> allow normal newline
            return None
        self.send_message()
        return 'break'

    def _on_ctrl_return(self, _event):
        self.send_message()
        return 'break'

    def send_message(self):
        if self._busy:
            return
        text = self.input_box.get('1.0', 'end-1c').strip()
        attached = list(getattr(self, '_pending_images', []))
        if not text and not attached:
            return
        self.input_box.delete('1.0', 'end')
        if attached:
            self._clear_pending_images()
            prompt_text = text or ('Analise esta imagem.' if len(attached) == 1 else 'Analise estas imagens.')
            user_entry: dict[str, Any] = {
                'role': 'user',
                'content': prompt_text,
                'images': [dict(item['payload']) for item in attached],
            }
            self.history.append(user_entry)
            self._append_user_message(text, attached)
        else:
            self.history.append({'role': 'user', 'content': text})
            self._append_message('Você', text, 'user_label', 'user_body')
        self._busy = True
        self.send_btn.configure(state='disabled', text='…')
        self._set_status('Pensando…')
        gen = self.generation
        snapshot = [dict(m) for m in self.history]

        def on_status(message: str) -> None:
            clean = (message or '').strip()
            if clean:
                self._run_on_ui(lambda msg=clean: self._on_live_status(gen, msg))

        def worker() -> None:
            ok = False
            payload: QuickChatResponse | str = 'Não foi possível obter resposta da IA. Tente novamente.'
            try:
                if ask_quick_chat_rich is _DEFAULT_ASK_QUICK_CHAT_RICH and ask_quick_chat is not _DEFAULT_ASK_QUICK_CHAT:
                    raw = ask_quick_chat(snapshot)
                    payload = raw if isinstance(raw, QuickChatResponse) else QuickChatResponse(text=str(raw))
                else:
                    settings = AppSettings.load()
                    payload = ask_quick_chat_rich(
                        snapshot,
                        settings=settings,
                        on_status=on_status,
                        enable_tools=True,
                    )
                ok = True
            except QuickChatError as exc:
                payload = str(exc)
            except Exception:
                payload = 'Não foi possível obter resposta da IA. Tente novamente.'
            finally:
                self.results.put((gen, ok, payload))
                self._run_on_ui(self._drain_results)

        threading.Thread(target=worker, daemon=True, name='quick-chat-ai').start()

    def _handle_result(self, gen: int, ok: bool, payload: QuickChatResponse | str) -> None:
        if gen != self.generation:
            return
        try:
            if ok:
                response = payload if isinstance(payload, QuickChatResponse) else QuickChatResponse(text=str(payload))
                self.history.append({'role': 'assistant', 'content': response.text, 'privacy_version': POLICY_VERSION})
                self.last_reply = response.text
                self.copy_btn.configure(state='normal', text='Copiar')
                self._render_ai_response(response)
            else:
                if self.history and self.history[-1]['role'] == 'user':
                    self.history.pop()
                self._append_message('', str(payload), 'error', 'error')
        except Exception:
            if self.history and self.history[-1]['role'] == 'user':
                self.history.pop()
            self._append_message('', 'Não foi possível exibir a resposta da IA.', 'error', 'error')
        finally:
            self._busy = False
            try:
                self.send_btn.configure(state='normal', text='Enviar')
            except tk.TclError:
                pass
            self._set_status('Pronto')
            try:
                if self.window.state() != 'withdrawn':
                    self.input_box.focus_set()
            except tk.TclError:
                pass

    def _drain_results(self) -> None:
        while not self.results.empty():
            gen, ok, payload = self.results.get()
            self._handle_result(gen, ok, payload)

    def _poll(self):
        try:
            if not self.window.winfo_exists():
                return
            while not self.commands.empty():
                cmd = self.commands.get()
                if cmd == 'stop':
                    self.root.destroy()
                    return
                if cmd == 'open':
                    self.show()

            self._drain_ui_callbacks()
            self._drain_results()
            self._poll_after = self.root.after(30, self._poll)
        except tk.TclError:
            self._poll_after = None
            return


if __name__ == '__main__':
    root = tk.Tk()
    root.withdraw()
    _configure_scrollbar_style(root)
    QuickChatWindow(root)
    root.mainloop()

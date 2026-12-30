"""System tray integration and process-wide single-instance guard."""
import ctypes
from ctypes import wintypes
from pathlib import Path
import webbrowser
import os
from PIL import Image, ImageDraw
from .autostart import AutostartManager

def draw_icon(state="idle", size=64):
    colors = {"idle": "#7c6cf2", "busy": "#db9c24", "success": "#278a69", "error": "#c44b55"}
    if state not in colors: raise ValueError("Unknown icon state")
    # Render large then downsample so the small tray image stays crisp.
    scale = 4
    image = Image.new("RGBA", (size * scale, size * scale))
    d = ImageDraw.Draw(image)
    s = size * scale / 64
    def coords(box): return tuple(round(x * s) for x in box)
    d.rounded_rectangle(coords((3, 3, 61, 61)), radius=round(16*s), fill=colors[state])
    d.arc(coords((14, 15, 35, 45)), 90, 290, fill="white", width=max(1, round(3*s)))
    d.arc(coords((29, 15, 50, 45)), 250, 90, fill="white", width=max(1, round(3*s)))
    d.line([coords((32, 16)), coords((32, 47))], fill="white", width=max(1, round(3*s)))
    d.line([coords((18, 28)), coords((26, 31)), coords((26, 38))], fill="white", width=max(1, round(2*s)))
    d.line([coords((45, 27)), coords((38, 31)), coords((38, 38))], fill="white", width=max(1, round(2*s)))
    d.polygon([coords((48, 7)), coords((50, 12)), coords((55, 14)), coords((50, 16)), coords((48, 21)), coords((46, 16)), coords((41, 14)), coords((46, 12))], fill="white")
    return image.resize((size, size), Image.Resampling.LANCZOS)

class SingleInstanceGuard:
    def __init__(self, name="Local\\Brain-Scrap Community", kernel32=None):
        self.kernel32 = kernel32 or ctypes.windll.kernel32
        self.name = name
        self.handle = None
    def acquire(self):
        if self.handle: return True
        create = self.kernel32.CreateMutexW
        try:
            create.restype = wintypes.HANDLE
            create.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        except AttributeError: pass
        self.handle = create(None, False, self.name)
        if not self.handle: raise OSError("CreateMutexW failed")
        if self.kernel32.GetLastError() == 183:
            self.kernel32.CloseHandle(self.handle); self.handle = None
            return False
        return True
    def release(self):
        if self.handle:
            self.kernel32.CloseHandle(self.handle); self.handle = None
    def __enter__(self):
        if not self.acquire(): raise RuntimeError("Brain-Scrap is already running")
        return self
    def __exit__(self, *args): self.release()

class BrainScrapTrayApp:
    def __init__(self, on_capture=None, dashboard_url="http://127.0.0.1:18765", domain_folder=None, autostart=None, on_quit=None, settings_store=None, on_menu=None, on_quick_chat=None):
        self.on_capture = on_capture or (lambda: None)
        self.on_menu = on_menu or (lambda: webbrowser.open(dashboard_url + '/#capturar='))
        self.on_quick_chat = on_quick_chat or (lambda: None)
        self.dashboard_url = dashboard_url
        self.domain_folder = Path(domain_folder) if domain_folder else None
        self.autostart = autostart or AutostartManager()
        self.on_quit = on_quit or (lambda: None)
        self.settings_store = settings_store
        self.icon = None
    def set_state(self, state):
        if self.icon:
            self.icon.icon = draw_icon(state)
            self.icon.title = "Brain-Scrap - " + state.capitalize()
    def _open_folder(self):
        if self.domain_folder and self.domain_folder.is_dir(): os.startfile(str(self.domain_folder))
    def _toggle_autostart(self, icon, item):
        enabled = not self.autostart.is_enabled()
        self.autostart.set_enabled(enabled)
        if self.settings_store:
            settings = self.settings_store.load()
            settings.desktop.start_with_windows = self.autostart.is_enabled()
            self.settings_store.save(settings)
    def run(self):
        import pystray
        menu = pystray.Menu(
            pystray.MenuItem("Capture Current Tab", lambda icon, item: self.on_capture(), default=True),
            pystray.MenuItem("Escolher captura…", lambda icon, item: self.on_menu()),
            pystray.MenuItem("Chat rápido IA", lambda icon, item: self.on_quick_chat()),
            pystray.MenuItem("Transcrição rápida", lambda icon, item: webbrowser.open(self.dashboard_url + '/transcricao')),
            pystray.MenuItem("Open Dashboard & Settings", lambda icon, item: webbrowser.open(self.dashboard_url)),
            pystray.MenuItem("Open Obsidian Domain Folder", lambda icon, item: self._open_folder(), enabled=lambda item: bool(self.domain_folder and self.domain_folder.is_dir())),
            pystray.MenuItem("Start with Windows", self._toggle_autostart, checked=lambda item: self.autostart.is_enabled()),
            pystray.MenuItem("Quit", self._quit),
        )
        self.icon = pystray.Icon("Brain-Scrap", draw_icon(), "Brain-Scrap - Idle", menu)
        self.icon.run()
    def _quit(self, icon, item):
        try: self.on_quit()
        finally: icon.stop()

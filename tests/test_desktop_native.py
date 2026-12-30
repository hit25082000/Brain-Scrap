import pytest
from brain_scrap.desktop.hotkeys import parse_hotkey, HotkeyManager
from brain_scrap.desktop import url_capture as capture
from brain_scrap.desktop.autostart import AutostartManager
from brain_scrap.desktop.tray import draw_icon, SingleInstanceGuard

@pytest.mark.parametrize("value,expected", [("F9", (0, 0x78)), ("Ctrl+Alt+S", (3, 83)), ("Shift+Win+F24", (12, 0x87))])
def test_parse(value, expected):
    assert parse_hotkey(value) == expected

@pytest.mark.parametrize("value", ["", "Ctrl+", "Ctrl+Ctrl+S", "Ctrl+Nope", "F25", "Ctrl+Alt"])
def test_invalid_hotkeys(value):
    with pytest.raises(ValueError): parse_hotkey(value)

def test_hotkey_status_without_start():
    status = HotkeyManager([], lambda _: None).reload_hotkeys(["F9", "Ctrl+"])
    assert status["F9"] == "not registered"
    assert "Invalid" in status["Ctrl+"]

@pytest.mark.parametrize("url,valid", [("https://example.com/a", True), ("http://example.org", True), ("file:///etc/passwd", False), ("https://", False), ("https://example.com/has space", False), ("https://example.com:bad", False)])
def test_url_validation(url, valid): assert capture.is_valid_url(url) == valid

def test_uia_capture_does_not_touch_clipboard(monkeypatch):
    monkeypatch.setattr(capture, "_foreground_window", lambda: (1, "chrome.exe", "Title"))
    monkeypatch.setattr(capture, "_uia_url", lambda hwnd: "https://example.com")
    monkeypatch.setattr(capture, "_clipboard_url", lambda hwnd: pytest.fail("clipboard touched"))
    result = capture.capture_active_browser_url()
    assert (result.url, result.method, result.window_title) == ("https://example.com", "uia", "Title")

def test_clipboard_fallback_and_disabled(monkeypatch):
    monkeypatch.setattr(capture, "_foreground_window", lambda: (1, "firefox.exe", ""))
    monkeypatch.setattr(capture, "_uia_url", lambda hwnd: None)
    monkeypatch.setattr(capture, "_clipboard_url", lambda hwnd: "https://fresh.example")
    assert capture.capture_active_browser_url().method == "clipboard"
    assert capture.capture_active_browser_url(False).url is None

def test_unknown_browser_never_copies(monkeypatch):
    monkeypatch.setattr(capture, "_foreground_window", lambda: (1, "other.exe", ""))
    monkeypatch.setattr(capture, "_clipboard_url", lambda hwnd: pytest.fail("clipboard touched"))
    assert capture.capture_active_browser_url().url is None

class Registry:
    HKEY_CURRENT_USER = 1; KEY_READ = 2; KEY_SET_VALUE = 4; REG_SZ = 1
    def __init__(self): self.values = {}
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def OpenKey(self, *args): return self
    def CreateKeyEx(self, *args): return self
    def QueryValueEx(self, key, name):
        if name not in self.values: raise FileNotFoundError
        return self.values[name], self.REG_SZ
    def SetValueEx(self, key, name, reserved, kind, value): self.values[name] = value
    def DeleteValue(self, key, name):
        if name not in self.values: raise FileNotFoundError
        del self.values[name]

def test_autostart_fake_registry():
    registry = Registry(); manager = AutostartManager(command='"app.exe"', backend=registry)
    assert not manager.is_enabled()
    manager.set_enabled(True); assert manager.is_enabled()
    manager.set_enabled(False); manager.set_enabled(False); assert not manager.is_enabled()

def test_icons():
    icons = [draw_icon(state) for state in ("idle", "busy", "success", "error")]
    assert all(icon.size == (64, 64) and icon.mode == "RGBA" for icon in icons)
    assert len({icon.tobytes() for icon in icons}) == 4
    with pytest.raises(ValueError): draw_icon("unknown")

class Kernel:
    def __init__(self, error=0): self.error = error; self.closed = []
    def CreateMutexW(self, *args): return 42
    def GetLastError(self): return self.error
    def CloseHandle(self, handle): self.closed.append(handle)

def test_mutex():
    kernel = Kernel(); guard = SingleInstanceGuard(kernel32=kernel)
    assert guard.acquire(); guard.release(); guard.release(); assert kernel.closed == [42]
    existing = Kernel(183); assert not SingleInstanceGuard(kernel32=existing).acquire(); assert existing.closed == [42]

@pytest.mark.parametrize('value,expected', [('x.com/user/status/1','https://x.com/user/status/1'), ('youtube.com/watch?v=1','https://youtube.com/watch?v=1'), ('example.com/path','https://example.com/path'), ('palavra de busca',None), ('search',None), ('file:///foo',None)])
def test_normalize_browser_url(value, expected):
    assert capture.normalize_browser_url(value) == expected


def test_uia_portuguese_and_com(monkeypatch):
    import sys, types
    calls = []
    class Init:
        def __enter__(self): calls.append('enter')
        def __exit__(self, *args): calls.append('exit')
    class Control:
        ControlTypeName = 'EditControl'; Name = 'Barra de endereço e pesquisa'; AutomationId = ''
        def GetValuePattern(self): return types.SimpleNamespace(Value='x.com/example')
    fake = types.SimpleNamespace(UIAutomationInitializerInThread=Init, ControlFromHandle=lambda h: object(), WalkControl=lambda *a, **k: [(Control(), 1)])
    monkeypatch.setitem(sys.modules, 'uiautomation', fake)
    assert capture._uia_url(1) == 'https://x.com/example'
    assert calls == ['enter', 'exit']


def test_browser_window_class(monkeypatch):
    monkeypatch.setattr(capture, '_foreground_window', lambda: (1, 'newbrowser.exe', ''))
    monkeypatch.setattr(capture, '_window_class', lambda hwnd: 'Chrome_WidgetWin_1')
    monkeypatch.setattr(capture, '_uia_url', lambda hwnd: 'https://example.com')
    assert capture.capture_active_browser_url(False).url == 'https://example.com'


def test_wait_for_held_modifiers(monkeypatch):
    class User:
        def __init__(self): self.calls = 0
        def GetAsyncKeyState(self, key):
            if key == 0x11:
                self.calls += 1
                return 0x8000 if self.calls == 1 else 0
            return 0
    monkeypatch.setattr(capture.time, 'sleep', lambda _: None)
    user = User()
    assert capture._wait_for_modifiers(user)
    assert user.calls >= 2

def test_comet_and_electron_exclusion(monkeypatch):
    monkeypatch.setattr(capture, '_window_class', lambda _: 'Chrome_WidgetWin_1')
    monkeypatch.setattr(capture, '_uia_url', lambda _: 'https://example.com')
    monkeypatch.setattr(capture, '_clipboard_url', lambda _: pytest.fail('clipboard touched'))
    monkeypatch.setattr(capture, '_foreground_window', lambda: (1, 'comet.exe', ''))
    assert 'comet.exe' in capture.BROWSERS
    assert capture.capture_active_browser_url().url == 'https://example.com'
    monkeypatch.setattr(capture, '_foreground_window', lambda: (1, 'obsidian.exe', ''))
    assert capture.capture_active_browser_url().url is None

def test_legacy_address_pattern(monkeypatch):
    import sys, types
    class Init:
        def __enter__(self): pass
        def __exit__(self, *args): pass
    class Control:
        ControlTypeName = 'EditControl'; Name = 'Address bar'; AutomationId = ''
        def GetValuePattern(self): return types.SimpleNamespace(Value='Search')
        def GetLegacyIAccessiblePattern(self): return types.SimpleNamespace(Value='example.com/path')
    fake = types.SimpleNamespace(UIAutomationInitializerInThread=Init, ControlFromHandle=lambda h: object(), WalkControl=lambda *a, **k: [(Control(), 1)])
    monkeypatch.setitem(sys.modules, 'uiautomation', fake)
    assert capture._uia_url(1) == 'https://example.com/path'

@pytest.mark.parametrize('value', ['comet://settings', 'chrome://settings', 'edge://settings', 'about:blank'])
def test_internal_pages_do_not_copy(monkeypatch, value):
    monkeypatch.setattr(capture, '_foreground_window', lambda: (1, 'comet.exe', ''))
    monkeypatch.setattr(capture, '_uia_url', lambda _: value)
    monkeypatch.setattr(capture, '_clipboard_url', lambda _: pytest.fail('clipboard touched'))
    result = capture.capture_active_browser_url()
    assert result.url is None and 'internal' in result.error.lower()

@pytest.mark.parametrize('value', ['x.com/foo/status/123?s=20', 'youtube.com/watch?v=abc&t=10s', 'medium.com/@author/post#section'])
def test_complex_schemeless_addresses(value):
    assert capture.normalize_browser_url(value) == 'https://' + value

def test_comet_placeholder_uses_clipboard(monkeypatch):
    monkeypatch.setattr(capture, '_foreground_window', lambda: (1, 'comet.exe', ''))
    monkeypatch.setattr(capture, '_uia_url', lambda _: 'Search or enter address')
    monkeypatch.setattr(capture, '_clipboard_url', lambda _: 'https://example.com')
    assert capture.capture_active_browser_url().method == 'clipboard'


def test_cursor_file_structure(tmp_path):
    import struct
    from PIL import Image
    from brain_scrap.desktop.cursor_feedback import make_cursor
    path = make_cursor(tmp_path / 'brain.cur')
    data = path.read_bytes()
    assert struct.unpack_from('<HHH', data) == (0, 2, 1)
    width, height, colors, reserved, x, y, size, offset = struct.unpack_from('<BBBBHHII', data, 6)
    assert (width, height, x, y, offset, size) == (32, 32, 0, 0, 22, len(data) - 22)
    import io
    assert Image.open(io.BytesIO(data[offset:])).size == (32, 32)


def test_cursor_flash_and_rapid_restore(tmp_path, monkeypatch):
    from brain_scrap.desktop import cursor_feedback as feedback
    from brain_scrap.config import DesktopSettings
    class User:
        def __init__(self): self.calls = []
        def LoadImageW(self, *args): return 1
        def CopyImage(self, *args): return 2
        def SetSystemCursor(self, handle, cursor): self.calls.append(('set', cursor)); return 1
        def DestroyCursor(self, handle): return 1
        def SystemParametersInfoW(self, *args): self.calls.append(('restore', args)); return 1
    class Timer:
        instances = []
        def __init__(self, delay, fn, args=()): self.fn, self.args = fn, args; self.instances.append(self)
        def start(self): pass
        def cancel(self): pass
        def fire(self): self.fn(*self.args)
    class Thread:
        def __init__(self, target, args, daemon): self.target, self.args = target, args
        def start(self): self.target(*self.args)
    user = User()
    monkeypatch.setattr(feedback, '_user32', lambda: user)
    monkeypatch.setattr(feedback.threading, 'Timer', Timer)
    monkeypatch.setattr(feedback.threading, 'Thread', Thread)
    flasher = feedback.BrainCursorFlasher(cache_dir=tmp_path)
    assert DesktopSettings().show_cursor_feedback is True
    flasher.flash(); flasher.flash()
    assert [v for kind, v in user.calls if kind == 'set'] == list(feedback.CURSORS) * 2
    Timer.instances[0].fire()
    assert not [v for kind, v in user.calls if kind == 'restore']
    Timer.instances[1].fire()
    assert [v for kind, v in user.calls if kind == 'restore'] == [(0x57, 0, None, 0)]
    flasher.flash(); flasher.restore(); flasher.restore()
    assert len([v for kind, v in user.calls if kind == 'restore']) == 2


def test_cursor_partial_failure_restores(tmp_path, monkeypatch):
    from brain_scrap.desktop import cursor_feedback as feedback
    class User:
        def __init__(self): self.sets = 0; self.restores = 0
        def LoadImageW(self, *args): return 1
        def CopyImage(self, *args): return 2
        def SetSystemCursor(self, *args): self.sets += 1; return self.sets == 1
        def DestroyCursor(self, *args): return 1
        def SystemParametersInfoW(self, *args): self.restores += 1; return 1
    user = User()
    monkeypatch.setattr(feedback, '_user32', lambda: user)
    flasher = feedback.BrainCursorFlasher(cache_dir=tmp_path)
    flasher._generation = 1
    flasher._apply(1)
    assert user.restores == 1
    flasher.restore()

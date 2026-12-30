"""Capture the URL of the foreground browser without using the clipboard when possible."""
from dataclasses import dataclass
import ctypes
from ctypes import wintypes
from urllib.parse import urlsplit
import time
import uuid
import re

BROWSERS = {"comet.exe", "chrome.exe", "msedge.exe", "brave.exe", "firefox.exe", "arc.exe", "opera.exe", "launcher.exe", "vivaldi.exe", "zen.exe", "chromium.exe", "vivaldi_proxy.exe", "librewolf.exe", "waterfox.exe", "floorp.exe", "tor browser.exe", "browser.exe", "yandex.exe", "duckduckgo.exe"}
NON_BROWSERS = {"obsidian.exe", "code.exe", "cursor.exe", "windsurf.exe", "antigravity.exe", "overclock.exe", "discord.exe", "slack.exe", "spotify.exe", "notion.exe", "teams.exe", "ms-teams.exe", "figma.exe", "electron.exe"}

def _internal_page(value):
    return isinstance(value, str) and value.lower().startswith(('comet://', 'chrome://', 'edge://', 'about:'))

@dataclass
class UrlCaptureResult:
    url: str | None = None
    browser: str | None = None
    window_title: str = ""
    method: str | None = None
    error: str | None = None

def is_valid_url(value):
    try:
        p = urlsplit(value)
        return p.scheme.lower() in ("http", "https") and bool(p.hostname) and not any(c.isspace() or ord(c) < 32 for c in value) and p.port != 0
    except (ValueError, TypeError):
        return False

def normalize_browser_url(value):
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value):
        return None
    if is_valid_url(value):
        return value
    if '://' in value or value.startswith('//'):
        return None
    candidate = 'https://' + value
    try:
        host = urlsplit(candidate).hostname or ''
        labels = host.rstrip('.').encode('idna').decode('ascii').split('.')
        if len(labels) < 2 or not all(re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?', label) for label in labels):
            return None
        if len(labels[-1]) < 2 or not re.search(r'[a-zA-Z]', labels[-1]):
            return None
        return candidate if is_valid_url(candidate) else None
    except (UnicodeError, ValueError):
        return None


def _window_class(hwnd):
    name = ctypes.create_unicode_buffer(256)
    ctypes.windll.user32.GetClassNameW(hwnd, name, len(name))
    return name.value

def _foreground_window():
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.GetForegroundWindow.restype = wintypes.HWND
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        raise OSError("No foreground window")
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    process = kernel32.OpenProcess(0x1000, False, pid.value)
    if not process:
        raise ctypes.WinError()
    try:
        size = wintypes.DWORD(32768)
        path = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size)):
            raise ctypes.WinError()
    finally:
        kernel32.CloseHandle(process)
    title = ctypes.create_unicode_buffer(user32.GetWindowTextLengthW(hwnd) + 1)
    user32.GetWindowTextW(hwnd, title, len(title))
    return hwnd, path.value.replace("/", "\\").rsplit("\\", 1)[-1].lower(), title.value

def _uia_url(hwnd):
    import uiautomation as auto
    with auto.UIAutomationInitializerInThread():
        root = auto.ControlFromHandle(hwnd)
        for control, _depth in auto.WalkControl(root, maxDepth=12):
            if control.ControlTypeName != "EditControl":
                continue
            name = (control.Name or "").lower()
            aid = (control.AutomationId or "").lower()
            named = any(x in name for x in ("address", "location", "endereço", "endereços", "adresse"))
            if not (named or aid in ("addresseditbox", "urlbar-input", "addressfield")):
                # Unnamed edit controls are accepted only inside browser toolbars.
                try:
                    parent = control.GetParentControl()
                    if not parent or parent.ControlTypeName != "ToolBarControl":
                        continue
                except Exception:
                    continue
            for pattern in ('GetValuePattern', 'GetLegacyIAccessiblePattern'):
                try:
                    raw = getattr(control, pattern)().Value
                    if _internal_page(raw):
                        return raw
                    value = normalize_browser_url(raw)
                    if value:
                        return value
                except Exception:
                    continue
    return None


def _wait_for_modifiers(user, timeout=2.0):
    deadline = time.monotonic() + timeout
    while any(user.GetAsyncKeyState(key) & 0x8000 for key in (0x10, 0x11, 0x12, 0x5B, 0x5C)):
        if time.monotonic() >= deadline:
            return False
        time.sleep(.02)
    return True

def _clipboard_url(hwnd):
    """Keep the original OLE data object alive and restore it after a fresh copy."""
    from ctypes import windll, byref, c_void_p, c_wchar_p, c_size_t
    u, k, ole = windll.user32, windll.kernel32, windll.ole32
    ole.OleInitialize(None)
    original = c_void_p()
    if ole.OleGetClipboard(byref(original)) != 0:
        ole.OleUninitialize()
        return None
    marker = "Brain-Scrap-" + uuid.uuid4().hex
    k.GlobalAlloc.restype = c_void_p
    k.GlobalLock.restype = c_void_p
    u.GetClipboardData.restype = c_void_p
    u.SetClipboardData.restype = c_void_p
    def write_marker():
        data = (marker + "\0").encode("utf-16-le")
        mem = k.GlobalAlloc(2, len(data))
        if not mem: raise OSError("GlobalAlloc failed")
        ptr = k.GlobalLock(c_void_p(mem))
        if not ptr:
            k.GlobalFree(c_void_p(mem)); raise OSError("GlobalLock failed")
        ctypes.memmove(ptr, data, len(data)); k.GlobalUnlock(c_void_p(mem))
        if not u.OpenClipboard(None):
            k.GlobalFree(c_void_p(mem)); raise OSError("Clipboard unavailable")
        try:
            if not u.EmptyClipboard() or not u.SetClipboardData(13, c_void_p(mem)):
                k.GlobalFree(c_void_p(mem)); raise OSError("Clipboard write failed")
        finally: u.CloseClipboard()
    try:
        if not _wait_for_modifiers(u):
            return None
        write_marker()
        if u.GetForegroundWindow() != hwnd:
            return None
        # Send the shortcuts only to the window that was inspected.
        for key in (0x4C, 0x43):
            u.keybd_event(0x11, 0, 0, 0); u.keybd_event(key, 0, 0, 0)
            u.keybd_event(key, 0, 2, 0); u.keybd_event(0x11, 0, 2, 0)
            time.sleep(.12)
        if not u.OpenClipboard(None): return None
        try:
            handle = u.GetClipboardData(13)
            if not handle: return None
            ptr = k.GlobalLock(c_void_p(handle))
            if not ptr: return None
            try: value = ctypes.wstring_at(ptr)
            finally: k.GlobalUnlock(c_void_p(handle))
            return (value if _internal_page(value) else normalize_browser_url(value)) if value != marker else None
        finally: u.CloseClipboard()
    finally:
        ole.OleSetClipboard(original)
        if original:
            # IUnknown::Release
            vtable = ctypes.cast(original, ctypes.POINTER(ctypes.POINTER(c_void_p))).contents
            ctypes.WINFUNCTYPE(ctypes.c_ulong, c_void_p)(vtable[2])(original)
        ole.OleUninitialize()

def capture_active_browser_url(allow_clipboard_fallback=True):
    try:
        hwnd, browser, title = _foreground_window()
    except Exception as exc:
        return UrlCaptureResult(error=str(exc))
    result = UrlCaptureResult(browser=browser, window_title=title)
    try:
        window_class = _window_class(hwnd)
    except Exception:
        window_class = ""
    if browser in NON_BROWSERS or (browser not in BROWSERS and window_class not in ("Chrome_WidgetWin_1", "MozillaWindowClass")):
        result.error = "Foreground window is not a supported browser"
        return result
    try: value = _uia_url(hwnd)
    except Exception: value = None
    if _internal_page(value):
        result.error = 'Browser internal pages cannot be captured'
        return result
    value = normalize_browser_url(value)
    if value:
        result.url, result.method = value, "uia"
        return result
    if allow_clipboard_fallback:
        try: value = _clipboard_url(hwnd)
        except Exception: value = None
        if _internal_page(value):
            result.error = 'Browser internal pages cannot be captured'
            return result
        value = normalize_browser_url(value)
        if value:
            result.url, result.method = value, "clipboard"
            return result
    result.error = "Could not capture a valid browser URL"
    return result

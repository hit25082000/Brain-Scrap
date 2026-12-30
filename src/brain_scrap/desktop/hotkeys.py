"""Global hotkeys on a dedicated Windows message-loop thread."""
import ctypes
from ctypes import wintypes
import threading

MODIFIERS = {"ALT": 1, "CTRL": 2, "CONTROL": 2, "SHIFT": 4, "WIN": 8, "WINDOWS": 8}

def parse_hotkey(value):
    parts = [part.strip().upper() for part in value.split("+")]
    if not parts or any(not p for p in parts): raise ValueError("Invalid hotkey")
    mods = 0
    for part in parts[:-1]:
        flag = MODIFIERS.get(part)
        if not flag or mods & flag: raise ValueError("Invalid or duplicate modifier")
        mods |= flag
    key = parts[-1]
    if len(key) == 1 and key.isascii() and key.isalnum(): vk = ord(key)
    elif key.startswith("F") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24: vk = 0x70 + int(key[1:]) - 1
    else: raise ValueError("Unsupported key")
    return mods, vk

class HotkeyManager:
    def __init__(self, hotkeys, on_trigger, *, extra_bindings=None):
        self.hotkeys = list(hotkeys)
        self.on_trigger = on_trigger
        self.extra_bindings = extra_bindings
        self._status = {}
        self._thread = None
        self._thread_id = None
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._reload_done = threading.Event()

    def _bindings(self):
        with self._lock:
            bindings = [(key, self.on_trigger) for key in self.hotkeys]
        if self.extra_bindings:
            # An existing capture shortcut always wins over a new default.
            existing = {key.casefold() for key, _ in bindings}
            bindings.extend((key, fn) for key, fn in self.extra_bindings().items()
                            if key and key.casefold() not in existing)
        return bindings

    def start(self):
        if self._thread and self._thread.is_alive(): return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if not self._ready.wait(5): raise RuntimeError("Hotkey thread did not start")

    def _run(self):
        try:
            user = ctypes.windll.user32
            self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
            msg = wintypes.MSG()
            user.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            registered = {}
            def register():
                for ident in registered: user.UnregisterHotKey(None, ident)
                registered.clear(); status = {}; seen = set()
                for ident, (item, callback) in enumerate(self._bindings(), 1):
                    try:
                        combo = parse_hotkey(item)
                        if combo in seen: raise ValueError("Duplicate hotkey")
                        seen.add(combo)
                        if user.RegisterHotKey(None, ident, combo[0] | 0x4000, combo[1]):
                            registered[ident] = (item, callback); status[item] = "registered"
                        else: status[item] = "registration failed"
                    except ValueError as exc: status[item] = str(exc)
                with self._lock: self._status = status
            register(); self._ready.set()
            while user.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == 0x0312 and msg.wParam in registered:
                    item, callback = registered[msg.wParam]
                    try: callback(item)
                    except Exception: pass
                elif msg.message == 0x8001:
                    register(); self._reload_done.set()
            for ident in registered: user.UnregisterHotKey(None, ident)
        except Exception as exc:
            with self._lock: self._status = {key: str(exc) for key in self.hotkeys}
            self._ready.set(); self._reload_done.set()
        finally: self._thread_id = None

    def stop(self):
        if self._thread_id:
            ctypes.windll.user32.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)
        if self._thread and self._thread is not threading.current_thread(): self._thread.join(timeout=5)

    def reload_hotkeys(self, hotkeys):
        with self._lock: self.hotkeys = list(hotkeys)
        if self._thread_id:
            self._reload_done.clear()
            if not ctypes.windll.user32.PostThreadMessageW(self._thread_id, 0x8001, 0, 0): raise OSError("Could not reload hotkeys")
            if not self._reload_done.wait(5): raise TimeoutError("Hotkey reload timed out")
        else:
            status = {}
            for key in self.hotkeys:
                try: parse_hotkey(key); status[key] = "not registered"
                except ValueError as exc: status[key] = str(exc)
            with self._lock: self._status = status
        return self.get_status()

    def get_status(self):
        with self._lock: return dict(self._status)

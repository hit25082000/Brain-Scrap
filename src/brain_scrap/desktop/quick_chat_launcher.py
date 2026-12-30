"""Lifetime management of the isolated Tk quick-chat process."""
import ctypes
from ctypes import wintypes
import logging
import os
import subprocess
import sys
import threading


def _allow_popup_foreground():
    if os.name != 'nt':
        return
    try:
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
        user32.AllowSetForegroundWindow.restype = wintypes.BOOL
        user32.AllowSetForegroundWindow(wintypes.DWORD(0xFFFFFFFF))  # ASFW_ANY
    except Exception:
        pass


class QuickChatLauncher:
    """Called from the hotkey loop or tray menu. Opens the quick AI chat popup instantaneously."""

    def __init__(self):
        self.process = None
        self._lock = threading.Lock()

    def trigger(self, _key=None):
        with self._lock:
            try:
                if self.process is None or self.process.poll() is not None:
                    self.process = subprocess.Popen(
                        [sys.executable, '-m', 'brain_scrap.desktop.quick_chat_popup'],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                    )
                _allow_popup_foreground()
                self.process.stdin.write(b'open\n')
                self.process.stdin.flush()
            except OSError:
                logging.getLogger(__name__).warning('Could not open quick chat window')
                self.process = None

    def stop(self):
        with self._lock:
            if self.process:
                try:
                    if self.process.stdin:
                        self.process.stdin.close()
                    self.process.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        self.process.terminate()
                    except OSError:
                        pass
                self.process = None

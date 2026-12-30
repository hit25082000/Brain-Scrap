"""Temporary Windows cursor feedback for a capture."""
import atexit
import ctypes
import io
import logging
import struct
import threading
from pathlib import Path

from PIL import Image, ImageDraw

from ..config import data_dir

log = logging.getLogger(__name__)
CURSORS = (32512, 32649, 32513)


def make_cursor(path: Path) -> Path:
    """Write a 32px PNG-backed CUR with its hotspot at (0, 0)."""
    image = Image.new('RGBA', (32, 32))
    draw = ImageDraw.Draw(image)
    draw.polygon([(0, 0), (0, 22), (5, 17), (9, 25), (13, 23), (9, 15), (16, 15)], fill='white', outline='#172033', width=1)
    draw.ellipse((15, 8, 30, 23), fill='#b8a0ef', outline='#35265c', width=1)
    draw.line([(22, 9), (22, 22)], fill='#60458a', width=1)
    draw.line([(18, 12), (20, 14), (18, 17), (20, 19)], fill='#60458a', width=1)
    draw.line([(26, 12), (24, 14), (26, 17), (24, 19)], fill='#60458a', width=1)
    draw.line([(27, 2), (27, 7)], fill='#35265c', width=1)
    draw.line([(24, 4), (30, 4)], fill='#35265c', width=1)
    png = io.BytesIO()
    image.save(png, format='PNG')
    payload = png.getvalue()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(struct.pack('<HHH', 0, 2, 1) + struct.pack('<BBBBHHII', 32, 32, 0, 0, 0, 0, len(payload), 22) + payload)
    return path


def _user32():
    user = ctypes.windll.user32
    # Handles are pointer-sized on 64-bit Windows.
    user.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user.LoadImageW.restype = ctypes.c_void_p
    user.CopyImage.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user.CopyImage.restype = ctypes.c_void_p
    user.SetSystemCursor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    user.SetSystemCursor.restype = ctypes.c_int
    user.DestroyCursor.argtypes = [ctypes.c_void_p]
    return user


class BrainCursorFlasher:
    def __init__(self, duration_seconds: float = 1.0, cache_dir: Path | None = None):
        self.duration_seconds = duration_seconds
        self.cache_dir = Path(cache_dir) if cache_dir is not None else data_dir() / 'cache'
        self._lock = threading.Lock()
        self._generation = 0
        self._timer = None
        self._active_user = None
        atexit.register(self.restore)

    def flash(self):
        try:
            with self._lock:
                self._generation += 1
                generation = self._generation
                if self._timer:
                    self._timer.cancel()
                timer = threading.Timer(self.duration_seconds, self._expire, args=(generation,))
                timer.daemon = True
                self._timer = timer
                timer.start()
            threading.Thread(target=self._apply, args=(generation,), daemon=True).start()
        except Exception:
            log.warning('Could not start cursor feedback', exc_info=True)
            self.restore()

    def _apply(self, generation):
        with self._lock:
            if generation != self._generation:
                return
            source = None
            try:
                user = _user32()
                path = make_cursor(self.cache_dir / 'brain-feedback.cur')
                source = user.LoadImageW(None, str(path), 2, 0, 0, 0x10)
                if not source:
                    raise OSError('LoadImageW failed')
                for cursor_id in CURSORS:
                    copy = user.CopyImage(source, 2, 0, 0, 0)
                    if not copy:
                        raise OSError('CopyImage failed')
                    # SetSystemCursor takes ownership only on success.
                    if not user.SetSystemCursor(copy, cursor_id):
                        user.DestroyCursor(copy)
                        raise OSError('SetSystemCursor failed')
                    self._active_user = user
            except Exception:
                log.warning('Could not apply cursor feedback', exc_info=True)
                self._restore_locked()
            finally:
                if source:
                    user.DestroyCursor(source)

    def _restore_locked(self):
        user, self._active_user = self._active_user, None
        if user:
            try:
                if not user.SystemParametersInfoW(0x0057, 0, None, 0):
                    self._active_user = user
                    log.warning('Could not restore system cursors')
            except Exception:
                self._active_user = user
                log.warning('Could not restore system cursors', exc_info=True)

    def _expire(self, generation):
        with self._lock:
            if generation == self._generation:
                self._timer = None
                self._generation += 1
                self._restore_locked()

    def restore(self):
        with self._lock:
            self._generation += 1
            if self._timer:
                self._timer.cancel()
                self._timer = None
            self._restore_locked()

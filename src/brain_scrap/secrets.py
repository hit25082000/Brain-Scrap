import base64
import ctypes
import json
import os
import tempfile
from ctypes import wintypes
from pathlib import Path
from .config import data_dir

SECRET_NAMES = ('APIFY_TOKEN', 'OPENAI_API_KEY', 'GEMINI_API_KEY', 'GROQ_API_KEY', 'OPENROUTER_API_KEY', 'WEBHOOK_TOKEN', 'TYPESAFE_API_KEY')

class _Blob(ctypes.Structure):
    _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_byte))]

def _crypt(data: bytes, protect: bool) -> bytes:
    if os.name != 'nt':
        raise OSError('Windows DPAPI is unavailable on this platform')
    buf = ctypes.create_string_buffer(data, len(data))
    source = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    target = _Blob()
    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    func = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    func.restype = wintypes.BOOL
    func.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    if not func(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel32.LocalFree(target.pbData)

class SecretStore:
    def __init__(self, directory: Path | None = None):
        self.path = Path(directory if directory is not None else data_dir()) / 'secrets.dpapi.json'
    def _read(self):
        return json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}
    def _validate(self, name):
        if name not in SECRET_NAMES:
            raise ValueError('Unsupported secret name')
    def _write(self, values):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        name = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent, delete=False) as f:
                name = f.name
                json.dump(values, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, self.path)
        finally:
            if name and os.path.exists(name): os.unlink(name)
    def set_secret(self, name, value):
        self._validate(name)
        if not value: raise ValueError('Secret must not be empty')
        values = self._read()
        values[name] = base64.b64encode(_crypt(value.encode('utf-8'), True)).decode('ascii')
        self._write(values)
    def get_secret(self, name):
        self._validate(name)
        value = self._read().get(name)
        return _crypt(base64.b64decode(value, validate=True), False).decode('utf-8') if value else (os.environ.get("BRAIN_SCRAP_COMMUNITY_" + name) or (os.environ.get("BRAIN_SCRAP_COMMUNITY_" + 'GOOGLE_API_KEY') if name == 'GEMINI_API_KEY' else None))
    def delete_secret(self, name):
        self._validate(name)
        values = self._read()
        if name in values:
            del values[name]
            self._write(values)
    def get_secret_status(self):
        values = self._read()
        def env_value(name):
            return os.environ.get("BRAIN_SCRAP_COMMUNITY_" + name) or (os.environ.get("BRAIN_SCRAP_COMMUNITY_" + 'GOOGLE_API_KEY') if name == 'GEMINI_API_KEY' else None)
        return {name: {'configured': bool(values.get(name) or env_value(name)), 'source': 'dpapi' if values.get(name) else ('env' if env_value(name) else None)} for name in SECRET_NAMES}

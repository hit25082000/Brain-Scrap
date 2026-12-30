"""Chromium Native Messaging bridge for starting Brain-Scrap on demand."""
from __future__ import annotations

import argparse
import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import BinaryIO
from urllib.error import URLError
from urllib.request import urlopen

HOST_NAME = "com.brain_scrap.community"
REGISTRY_PATHS = (
    r"Software\Google\Chrome\NativeMessagingHosts" + "\\" + HOST_NAME,
    r"Software\Microsoft\Edge\NativeMessagingHosts" + "\\" + HOST_NAME,
    r"Software\BraveSoftware\Brave-Browser\NativeMessagingHosts" + "\\" + HOST_NAME,
    r"Software\Chromium\NativeMessagingHosts" + "\\" + HOST_NAME,
    r"Software\Perplexity\Comet\NativeMessagingHosts" + "\\" + HOST_NAME,
)


def extension_origin() -> str:
    """Trust only the explicitly paired, unpacked extension in this profile."""
    from ..config import data_dir
    value = os.environ.get("BRAIN_SCRAP_COMMUNITY_EXTENSION_ID", "")
    if not value:
        path = data_dir() / "native-host" / f"{HOST_NAME}.json"
        try:
            origin, = json.loads(path.read_text(encoding="utf-8"))["allowed_origins"]
            if not isinstance(origin, str) or not origin.startswith("chrome-extension://"):
                return ""
            value = origin.removeprefix("chrome-extension://").removesuffix("/")
        except (OSError, ValueError, TypeError, KeyError):
            return ""
    if len(value) != 32 or any(c not in "abcdefghijklmnop" for c in value):
        return ""
    return f"chrome-extension://{value}"


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _read_exact(stream: BinaryIO, length: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < length:
        chunk = stream.read(length - len(chunks))
        if not chunk:
            if not chunks:
                return b""
            raise EOFError("Native message ended before its declared length.")
        chunks.extend(chunk)
    return bytes(chunks)


def read_message(stream: BinaryIO = None):
    stream = stream or sys.stdin.buffer
    header = _read_exact(stream, 4)
    if not header:
        return None
    (length,) = struct.unpack("<I", header)
    payload = _read_exact(stream, length)
    if len(payload) != length:
        raise EOFError("Native message payload is incomplete.")
    return json.loads(payload.decode("utf-8"))


def write_message(message, stream: BinaryIO = None) -> None:
    stream = stream or sys.stdout.buffer
    payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
    stream.write(struct.pack("<I", len(payload)))
    stream.write(payload)
    stream.flush()


def _health_ok(port: int) -> bool:
    try:
        with urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.5) as response:
            return response.status == 200
    except (OSError, URLError, ValueError):
        return False


def ensure_app_running(port: int = 18765, timeout: float = 10.0) -> bool:
    if _health_ok(port):
        return True
    root = _project_root()
    pythonw = root / ".venv" / "Scripts" / "pythonw.exe"
    flags = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
             | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
             | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    subprocess.Popen(
        [str(pythonw), "-m", "brain_scrap"], cwd=str(root), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags,
        close_fds=True,
    )
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if _health_ok(port):
            return True
        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
    return _health_ok(port)


def build_native_host_manifest(extension_id: str, host_cmd_path: str | Path) -> dict:
    if len(extension_id) != 32 or any(char not in "abcdefghijklmnop" for char in extension_id):
        raise ValueError("extension_id must be a 32-character Chromium extension ID.")
    return {
        "name": HOST_NAME,
        "description": "Starts the local Brain-Scrap app for the browser extension.",
        "path": str(Path(host_cmd_path).resolve()),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{extension_id}/"],
    }


def _registry_default():
    if os.name != "nt":
        raise OSError("Native Messaging registration is available only on Windows.")
    import winreg
    return winreg


def _registry_set(registry, key_path: str, value: str) -> None:
    with registry.CreateKeyEx(registry.HKEY_CURRENT_USER, key_path, 0, registry.KEY_SET_VALUE) as key:
        registry.SetValueEx(key, "", 0, registry.REG_SZ, value)


def _registry_delete(registry, key_path: str) -> None:
    try:
        with registry.OpenKey(registry.HKEY_CURRENT_USER, key_path, 0, registry.KEY_SET_VALUE) as key:
            registry.DeleteValue(key, "")
    except FileNotFoundError:
        pass


def install_native_host(data_dir: str | Path, extension_id: str, project_root: str | Path,
                        registry_writer=None) -> dict:
    data_dir = Path(data_dir)
    project_root = Path(project_root).resolve()
    host_dir = data_dir / "native-host"
    host_dir.mkdir(parents=True, exist_ok=True)
    batch_path = host_dir / "brain_scrap_host.bat"
    python_path = project_root / ".venv" / "Scripts" / "python.exe"
    batch_path.write_text(
        "@echo off\r\n" + subprocess.list2cmdline([str(python_path), "-m", "brain_scrap.desktop.native_host"]) + "\r\n",
        encoding="utf-8",
    )
    manifest_path = host_dir / f"{HOST_NAME}.json"
    manifest_path.write_text(
        json.dumps(build_native_host_manifest(extension_id, batch_path), indent=2) + "\n",
        encoding="utf-8",
    )
    registry = registry_writer or _registry_default()
    for key_path in REGISTRY_PATHS:
        _registry_set(registry, key_path, str(manifest_path.resolve()))
    return {"batch": batch_path, "manifest": manifest_path, "registry_paths": REGISTRY_PATHS}


def unregister_native_host(data_dir: str | Path, registry_writer=None) -> None:
    registry = registry_writer or _registry_default()
    for key_path in REGISTRY_PATHS:
        _registry_delete(registry, key_path)
    host_dir = Path(data_dir) / "native-host"
    for filename in (f"{HOST_NAME}.json", "brain_scrap_host.bat"):
        try:
            (host_dir / filename).unlink()
        except FileNotFoundError:
            pass


def run_host(input_stream: BinaryIO = None, output_stream: BinaryIO = None) -> int:
    input_stream = input_stream or sys.stdin.buffer
    output_stream = output_stream or sys.stdout.buffer
    while True:
        message = read_message(input_stream)
        if message is None:
            return 0
        if message.get("action") == "launch":
            try:
                running = ensure_app_running()
                reply = {"ok": running, "message": "Brain-Scrap is ready." if running else "Brain-Scrap did not become ready."}
            except Exception:
                reply = {"ok": False, "message": "Brain-Scrap could not be started."}
        else:
            reply = {"ok": False, "message": "Unsupported native host action."}
        write_message(reply, output_stream)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--register", metavar="EXTENSION_ID")
    group.add_argument("--unregister", action="store_true")
    args = parser.parse_args(argv)
    from ..config import data_dir
    if args.register:
        extension_id = args.register
        result = install_native_host(data_dir(), extension_id, _project_root())
        print(f"Registered {HOST_NAME} for {len(result['registry_paths'])} Chromium browsers.")
        return 0
    if args.unregister:
        unregister_native_host(data_dir())
        print(f"Unregistered {HOST_NAME}.")
        return 0
    return run_host()


if __name__ == "__main__":
    raise SystemExit(main())

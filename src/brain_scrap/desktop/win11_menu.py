"""Build and manage the current-user sparse MSIX File Explorer command."""
from __future__ import annotations

import json
import ctypes
import os
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from .explorer_menu import create_icon

PACKAGE_NAME = "BrainScrap.Community"
CLSID = "420EA57E-FDE2-4325-A126-57A42C79D310"
MANIFEST = Path(__file__).resolve().parents[3] / "native" / "explorer_command" / "AppxManifest.xml"
MENU_DIR = MANIFEST.parent
SDK_BIN = Path(r"C:\Program Files (x86)\Windows Kits\10\bin\10.0.26100.0\x64")


def project_root() -> Path:
    return MANIFEST.parents[2]


def generate_package_assets(directory: str | Path = MENU_DIR / "Assets") -> list[Path]:
    """Generate the required neutral package logos and runtime icon."""
    from PIL import Image, ImageDraw

    output = Path(directory)
    output.mkdir(parents=True, exist_ok=True)
    paths = []
    for filename, size in (("Square44x44Logo.png", 44), ("Square150x150Logo.png", 150), ("StoreLogo.png", 50)):
        image = Image.new("RGBA", (size, size), (118, 101, 216, 255))
        draw = ImageDraw.Draw(image)
        scale = size / 64
        draw.arc((13 * scale, 15 * scale, 34 * scale, 47 * scale), 90, 290, fill="white", width=max(1, round(4 * scale)))
        draw.arc((30 * scale, 15 * scale, 51 * scale, 47 * scale), 250, 90, fill="white", width=max(1, round(4 * scale)))
        draw.line((32 * scale, 15 * scale, 32 * scale, 48 * scale), fill="white", width=max(1, round(3 * scale)))
        image.save(output / filename, format="PNG")
        paths.append(output / filename)
    return paths


def validate_manifest(manifest_path: str | Path = MANIFEST) -> dict:
    path = Path(manifest_path)
    root = ET.parse(path).getroot()
    ns = {"p": "http://schemas.microsoft.com/appx/manifest/foundation/windows10",
          "u10": "http://schemas.microsoft.com/appx/manifest/uap/windows10/10",
          "com": "http://schemas.microsoft.com/appx/manifest/com/windows10",
          "d4": "http://schemas.microsoft.com/appx/manifest/desktop/windows10/4"}
    classes = root.findall(".//com:Class", ns)
    verbs = root.findall(".//d4:Verb", ns)
    if not any((entry.get("Id") or "").upper() == CLSID for entry in classes):
        raise ValueError("Manifest COM class CLSID does not match the native command")
    if not any((entry.get("Clsid") or "").upper() == CLSID for entry in verbs):
        raise ValueError("Manifest context-menu verb CLSID does not match the native command")
    if root.find("p:Properties/u10:AllowExternalContent", ns) is None or root.find("p:Properties/u10:AllowExternalContent", ns).text != "true":
        raise ValueError("Manifest must allow external content for sparse registration")
    if not root.findall(".//d4:Extension[@Category='windows.fileExplorerContextMenus']", ns):
        raise ValueError("Manifest is missing the modern File Explorer context menu extension")
    required = ("Assets/Square44x44Logo.png", "Assets/Square150x150Logo.png", "Assets/StoreLogo.png")
    missing = [item for item in required if not (path.parent / item).is_file()]
    if missing:
        raise FileNotFoundError("Missing package assets: " + ", ".join(missing))
    return {"package": PACKAGE_NAME, "clsid": CLSID, "assets": [str(path.parent / item) for item in required]}


def _run(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=check, capture_output=True, text=True, encoding="utf-8", errors="replace")


def build_package() -> Path:
    root = project_root()
    build_script = MENU_DIR / "build.ps1"
    _run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(build_script)])
    generate_package_assets()
    # Appx assets referenced by a sparse manifest are resolved beside the external app.
    external_assets = root / "Assets"
    external_assets.mkdir(parents=True, exist_ok=True)
    for asset in (MENU_DIR / "Assets").glob("*.png"):
        (external_assets / asset.name).write_bytes(asset.read_bytes())
    create_icon(Path(os.environ.get("APPDATA", Path.home())) / "Brain-Scrap Community" / "assets" / "brain_scrap.ico")
    validate_manifest()
    makeappx = SDK_BIN / "makeappx.exe"
    if not makeappx.is_file():
        raise FileNotFoundError(f"Windows SDK makeappx.exe not found: {makeappx}")
    staging = Path(tempfile.mkdtemp(prefix="brain-scrap-msix-"))
    try:
        (staging / "Assets").mkdir()
        (staging / "AppxManifest.xml").write_bytes(MANIFEST.read_bytes())
        for asset in (MENU_DIR / "Assets").glob("*.png"):
            (staging / "Assets" / asset.name).write_bytes(asset.read_bytes())
        package = MENU_DIR / "BrainScrapSparse.msix"
        # Referenced executable and COM DLL intentionally live at the registered external location.
        _run([str(makeappx), "pack", "/d", str(staging), "/p", str(package), "/o", "/nv"])
    finally:
        import shutil
        shutil.rmtree(staging, ignore_errors=True)
    return package


def _powershell(script: str) -> subprocess.CompletedProcess:
    return _run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script])


def is_admin() -> bool:
    """Return whether this process has an elevated Windows administrator token."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def install_win11_menu() -> dict:
    if not is_admin():
        raise RuntimeError("Administrator elevation is required to trust the signing certificate in LocalMachine\\TrustedPeople. Run Install Win11 Top Menu.bat and approve the UAC prompt.")
    package = build_package()
    cert_dir = Path(os.environ.get("APPDATA", Path.home())) / "Brain-Scrap Community" / "certificates"
    cert_dir.mkdir(parents=True, exist_ok=True)
    cert_file = cert_dir / "BrainScrapCommunity.cer"
    security_module = r"C:\Windows\System32\WindowsPowerShell\v1.0\Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1"
    cert_script = (
        f"Import-Module '{security_module}'; "
        "$cert = Get-ChildItem Cert:\\CurrentUser\\My | Where-Object { $_.Subject -eq 'CN=BrainScrapCommunity' } | "
        "Sort-Object NotAfter -Descending | Select-Object -First 1; "
        "if (-not $cert) { $cert = New-SelfSignedCertificate -Type CodeSigningCert -Subject 'CN=BrainScrapCommunity' "
        "-CertStoreLocation 'Cert:\\CurrentUser\\My' -KeyAlgorithm RSA -KeyLength 2048 -HashAlgorithm SHA256 }; "
        f"Export-Certificate -Cert $cert -FilePath '{cert_file}' -Force | Out-Null; "
        "$stale = Get-ChildItem Cert:\\CurrentUser\\Root | Where-Object { $_.Subject -eq 'CN=BrainScrapCommunity' }; "
        "if ($stale) { $stale | Remove-Item -Force }; "
        "$cert.Thumbprint"
    )
    cert_output = _powershell(cert_script).stdout.strip().splitlines()
    if not cert_output or len(cert_output[-1]) != 40:
        raise RuntimeError("Unable to create or locate the BrainScrapCommunity signing certificate")
    cert = cert_output[-1]
    _powershell(
        f"Import-Module '{security_module}'; "
        f"if (-not (Get-ChildItem Cert:\\LocalMachine\\TrustedPeople | Where-Object Thumbprint -eq '{cert}')) "
        f"{{ Import-Certificate -FilePath '{cert_file}' -CertStoreLocation 'Cert:\\LocalMachine\\TrustedPeople' | Out-Null }}"
    )
    signtool = SDK_BIN / "signtool.exe"
    if not signtool.is_file():
        raise FileNotFoundError(f"Windows SDK signtool.exe not found: {signtool}")
    _run([str(signtool), "sign", "/fd", "SHA256", "/sha1", cert, str(package)])
    register = f"Add-AppxPackage -Path '{package}' -ExternalLocation '{project_root()}' -ForceUpdateFromAnyVersion"
    _powershell(register)
    status = get_win11_menu_status()
    if not status.get("installed"):
        raise RuntimeError("Sparse package registration completed but Get-AppxPackage did not report it")
    return {"installed": True, "package": str(package), "version": status["version"], "status": status["status"]}


def uninstall_win11_menu() -> dict:
    _powershell(f"$package = Get-AppxPackage -Name '{PACKAGE_NAME}' -ErrorAction SilentlyContinue; if ($package) {{ Remove-AppxPackage -Package $package.PackageFullName }}")
    return {"installed": False}


def get_win11_menu_status() -> dict:
    result = _powershell("$package = Get-AppxPackage *BrainScrap* -ErrorAction SilentlyContinue | Where-Object Name -eq 'BrainScrap.Community' | Select-Object -First 1; if ($package) { [pscustomobject]@{ Name=$package.Name; Version=$package.Version.ToString(); Status=$package.Status.ToString(); PackageFullName=$package.PackageFullName } | ConvertTo-Json -Compress }")
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return {"installed": False, "status": "NotFound"}
    data = json.loads(lines[-1])
    return {"installed": True, "name": data["Name"], "version": data["Version"], "status": data["Status"], "package_full_name": data["PackageFullName"]}

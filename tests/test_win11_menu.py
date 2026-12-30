import xml.etree.ElementTree as ET
from types import SimpleNamespace

from brain_scrap.desktop import win11_menu


def test_manifest_matches_dll_and_has_required_assets(tmp_path):
    assets = tmp_path / "Assets"
    assets.mkdir()
    for name in ("Square44x44Logo.png", "Square150x150Logo.png", "StoreLogo.png"):
        (assets / name).write_bytes(b"png-test")
    manifest = tmp_path / "AppxManifest.xml"
    manifest.write_text(win11_menu.MANIFEST.read_text(encoding="utf-8"), encoding="utf-8")
    assert ET.parse(manifest).getroot().tag.endswith("Package")
    result = win11_menu.validate_manifest(manifest)
    assert result["clsid"] == win11_menu.CLSID
    assert len(result["assets"]) == 3


def test_dll_exports_required_factory_functions():
    dll = win11_menu.MENU_DIR / "bin" / "BrainScrapContextMenu.dll"
    if not dll.is_file():
        import pytest
        pytest.skip("Compile native/explorer_command/build.ps1 to check DLL exports")
    assert dll.is_file()
    content = dll.read_bytes()
    assert b"DllGetClassObject" in content
    assert b"DllCanUnloadNow" in content


def test_status_reports_not_installed_when_powershell_is_empty(monkeypatch):
    monkeypatch.setattr(win11_menu, "_powershell", lambda script: type("Result", (), {"stdout": ""})())
    assert win11_menu.get_win11_menu_status() == {"installed": False, "status": "NotFound"}


def test_status_parses_mocked_package(monkeypatch):
    payload = '{"Name":"BrainScrap.Community","Version":"1.0.0.0","Status":"Ok","PackageFullName":"BrainScrap.Community_1.0.0.0_x64__test"}'
    monkeypatch.setattr(win11_menu, "_powershell", lambda script: type("Result", (), {"stdout": payload})())
    status = win11_menu.get_win11_menu_status()
    assert status["installed"] is True
    assert status["status"] == "Ok"


def test_is_admin_uses_windows_admin_check(monkeypatch):
    class Shell32:
        @staticmethod
        def IsUserAnAdmin():
            return 1

    class Windll:
        shell32 = Shell32()

    monkeypatch.setattr(win11_menu.ctypes, "windll", Windll(), raising=False)
    assert win11_menu.is_admin() is True


def test_install_trusts_machine_certificate_then_registers_and_verifies(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    package = tmp_path / "BrainScrapSparse.msix"
    package.write_bytes(b"mock-msix")
    monkeypatch.setattr(win11_menu, "is_admin", lambda: True)
    monkeypatch.setattr(win11_menu, "build_package", lambda: package)
    monkeypatch.setattr(win11_menu, "project_root", lambda: tmp_path)
    monkeypatch.setattr(win11_menu, "SDK_BIN", tmp_path)
    (tmp_path / "signtool.exe").write_bytes(b"mock")
    monkeypatch.setattr(win11_menu, "_run", lambda *args, **kwargs: SimpleNamespace(stdout="", stderr=""))
    thumbprint = "A" * 40
    package_json = '{"Name":"BrainScrap.Community","Version":"1.0.0.0","Status":"Ok","PackageFullName":"BrainScrap.Community_1.0.0.0_x64__test"}'
    scripts = []

    def powershell(script):
        scripts.append(script)
        if "Export-Certificate" in script:
            return SimpleNamespace(stdout=thumbprint)
        if "Get-AppxPackage *BrainScrap*" in script:
            return SimpleNamespace(stdout=package_json)
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(win11_menu, "_powershell", powershell)
    result = win11_menu.install_win11_menu()

    assert result["installed"] is True
    assert any("Cert:\\LocalMachine\\TrustedPeople" in script and "Import-Certificate" in script for script in scripts)
    assert any("Cert:\\CurrentUser\\Root" in script and "Remove-Item" in script for script in scripts)
    assert any("Add-AppxPackage -Path" in script and "-ExternalLocation" in script and "-ForceUpdateFromAnyVersion" in script for script in scripts)
    assert any("Get-AppxPackage *BrainScrap*" in script for script in scripts)


def test_install_requires_elevation(monkeypatch):
    monkeypatch.setattr(win11_menu, "is_admin", lambda: False)
    monkeypatch.setattr(win11_menu, "build_package", lambda: (_ for _ in ()).throw(AssertionError("must not build before elevation")))
    try:
        win11_menu.install_win11_menu()
    except RuntimeError as error:
        assert "elevation" in str(error).lower()
    else:
        raise AssertionError("expected an elevation error")


def test_installer_batch_requests_uac_and_reports_result():
    batch = (win11_menu.project_root() / "Install Win11 Top Menu.bat").read_text(encoding="utf-8")
    assert "net session >nul 2>&1" in batch
    assert "Start-Process -FilePath '%~f0' -Verb RunAs" in batch
    assert 'cd /d "%~dp0"' in batch
    assert '".venv\\Scripts\\python.exe" -m brain_scrap --install-win11-menu' in batch
    assert "SUCCESS:" in batch and "ERROR:" in batch and "pause" in batch

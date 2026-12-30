from pathlib import Path
import pytest

def test_community_profile_is_local(monkeypatch,tmp_path):
    from brain_scrap.config import AppSettings,data_dir
    from brain_scrap.secrets import SecretStore
    monkeypatch.setenv("BRAIN_SCRAP_DATA_DIR",str(tmp_path/"legacy"))
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_DIR",str(tmp_path/"fresh"))
    monkeypatch.setenv("OPENAI_API_KEY","synthetic")
    assert data_dir()==tmp_path/"fresh"
    settings=AppSettings.load()
    assert Path(settings.obsidian.vault_path)==data_dir()/"Notas"
    assert Path(settings.obsidian.vault_path).is_dir()
    assert not SecretStore().get_secret("OPENAI_API_KEY")
    from brain_scrap.quick_chat import resolve_quick_chat_provider
    assert resolve_quick_chat_provider(settings, None) is None
    assert not settings.formatter.provider and not settings.transcription.model
    assert not settings.thought_analysis.model
    assert not settings.apify.enabled and not settings.scraping.use_jina_reader

def test_dashboard_protects_first_run():
    base=Path(__file__).parents[1]/"src/brain_scrap/desktop/static"
    page=(base/"index.html").read_text(encoding="utf-8")
    script=(base/"app.js").read_text(encoding="utf-8")
    assert "id=\"destination\"" in page
    assert "confirm(" in script and "Excluir do histórico" in script
    assert "Tentar carregar novamente" in page


def test_extension_follows_registered_profile(monkeypatch,tmp_path):
    from brain_scrap.desktop.native_host import HOST_NAME, extension_origin, build_native_host_manifest
    import json
    monkeypatch.delenv("BRAIN_SCRAP_COMMUNITY_EXTENSION_ID", raising=False)
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_DIR",str(tmp_path))
    assert not extension_origin()
    folder = tmp_path / "native-host"
    folder.mkdir()
    manifest = build_native_host_manifest("b"*32, folder/"start.bat")
    (folder / (HOST_NAME+".json")).write_text(json.dumps(manifest),encoding="utf8")
    assert extension_origin() == "chrome-extension://" + "b"*32

"""Regression tests never consume the user's authenticated subscription."""
import pytest


@pytest.fixture(autouse=True)
def isolate_codex_inference(monkeypatch):
    from brain_scrap.codex_analysis import CodexAnalysis
    def unavailable(*args, **kwargs):
        raise RuntimeError('Codex simulado indisponível durante testes automatizados.')
    monkeypatch.setattr(CodexAnalysis, 'generate', unavailable)

@pytest.fixture(autouse=True)
def fresh_profile(tmp_path, monkeypatch):
    import os
    for key in os.environ.copy():
        if key.startswith("BRAIN_SCRAP_COMMUNITY_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_EXTENSION_ID", "a" * 32)
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_DIR", str(tmp_path / "profile"))

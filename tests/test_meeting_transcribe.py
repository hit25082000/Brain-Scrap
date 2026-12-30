from types import SimpleNamespace

from brain_scrap.meeting import transcribe


def test_assigns_unique_and_ambiguous_speakers():
    names = {}
    turns = [(0.0, 2.0, "A"), (2.0, 4.0, "B"), (3.0, 3.5, "A")]
    assert transcribe._speaker_for_word(0.2, 0.8, turns, names) == "Participante 1"
    assert transcribe._speaker_for_word(2.1, 2.5, turns, names) == "Participante 2"
    assert transcribe._speaker_for_word(3.1, 3.3, turns, names) == "Inconclusivo"
    assert transcribe._speaker_for_word(4.1, 4.3, turns, names) == "Inconclusivo"
    assert transcribe._speaker_for_word(0.9, 1.2, turns, names) == "Participante 1"


def test_transcription_preserves_offsets_sources_and_order(monkeypatch, tmp_path):
    monkeypatch.setattr(transcribe, "preflight_models", lambda: {"ok": True, "missing": []})
    monkeypatch.setattr(transcribe, "_load_local_models", lambda: (object(), object()))
    monkeypatch.setattr(transcribe, "_normalize_audio", lambda source, destination: None)
    monkeypatch.setattr(transcribe, "_diarization", lambda diarizer, audio: [(0, 2, "A")])
    monkeypatch.setattr(transcribe, "_words", lambda model, path: iter(
        [(0.2, 0.5, "Olá")] if path.name == "tab.wav" else [(0.0, 0.1, "Oi")]
    ))
    result = transcribe.transcribe_meeting(tmp_path / "tab", tmp_path / "mic", tab_offset=1, microphone_offset=0.5)
    assert result == [
        {"start": 0.5, "end": 0.6, "text": "Oi", "speaker": "Microfone", "source": "microphone"},
        {"start": 1.2, "end": 1.5, "text": "Olá", "speaker": "Participante 1", "source": "tab"},
    ]


def test_absent_models_never_load(monkeypatch, tmp_path):
    monkeypatch.setattr(transcribe, "preflight_models", lambda: {"ok": False, "missing": ["modelo"]})
    monkeypatch.setattr(transcribe, "_load_local_models", lambda: (_ for _ in ()).throw(AssertionError("loaded")))
    import pytest
    with pytest.raises(RuntimeError, match="modelo"):
        transcribe.transcribe_meeting(tmp_path / "tab", tmp_path / "mic")

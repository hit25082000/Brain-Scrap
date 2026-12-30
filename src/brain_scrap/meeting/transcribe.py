"""Transcription and speaker diarization for two locally captured tracks."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import wave

from ..config import data_dir


def _model_paths():
    root = data_dir() / "models"
    return (
        Path(os.environ.get("BRAIN_SCRAP_COMMUNITY_WHISPER_MODEL") or root / "faster-whisper-small"),
        Path(os.environ.get("BRAIN_SCRAP_COMMUNITY_DIARIZATION_MODEL") or root / "pyannote-community-1"),
    )


def preflight_models():
    """Return actionable prerequisites without attempting a model download."""
    whisper_path, diarization_path = _model_paths()
    missing = []
    for module, package in (("faster_whisper", "faster-whisper"), ("pyannote", "pyannote.audio"), ("torch", "torch"), ("numpy", "numpy")):
        if importlib.util.find_spec(module) is None:
            missing.append(package)
    if shutil.which("ffmpeg") is None:
        missing.append("ffmpeg")
    if not (whisper_path / "model.bin").is_file():
        missing.append(f"modelo Faster Whisper em {whisper_path}")
    if not (diarization_path / "config.yaml").is_file():
        missing.append(f"modelo pyannote Community-1 em {diarization_path}")
    return {"ok": not missing, "missing": missing}


def _normalize_audio(source, destination):
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-vn",
         "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-y", str(destination)],
        check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _load_local_models():
    # The pipeline must not contact the model hub during a meeting. Models must be
    # downloaded separately and the diarization config must reference local files.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["PYANNOTE_METRICS_ENABLED"] = "0"
    from faster_whisper import WhisperModel
    from pyannote.audio import Pipeline

    whisper_path, diarization_path = _model_paths()
    whisper = WhisperModel(str(whisper_path), device="cpu", compute_type="int8", local_files_only=True)
    diarizer = Pipeline.from_pretrained(str(diarization_path))
    if diarizer is None:
        raise RuntimeError("Não foi possível carregar o modelo local de diarização.")
    return whisper, diarizer


def _diarization(diarizer, audio):
    import numpy as np
    import torch

    with wave.open(str(audio), "rb") as stream:
        if stream.getnchannels() != 1 or stream.getsampwidth() != 2 or stream.getframerate() != 16000:
            raise ValueError("Áudio normalizado inválido.")
        samples = np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2").astype("float32") / 32768.0
    output = diarizer({"waveform": torch.from_numpy(samples).unsqueeze(0), "sample_rate": 16000})
    return [(float(turn.start), float(turn.end), str(speaker))
            for turn, _, speaker in output.speaker_diarization.itertracks(yield_label=True)]


def _speaker_for_word(start, end, turns, names):
    """Label ambiguous or overlapping intervals as inconclusive."""
    overlaps = {}
    for turn_start, turn_end, speaker in turns:
        overlap = max(0.0, min(end, turn_end) - max(start, turn_start))
        if overlap:
            overlaps[speaker] = overlaps.get(speaker, 0.0) + overlap
    if len(overlaps) != 1:
        return "Inconclusivo"
    speaker = next(iter(overlaps))
    if overlaps[speaker] < (end - start) * 0.5:
        return "Inconclusivo"
    return names.setdefault(speaker, f"Participante {len(names) + 1}")


def _words(model, path):
    segments, _ = model.transcribe(str(path), word_timestamps=True, vad_filter=True)
    for segment in segments:
        words = getattr(segment, "words", None) or []
        for word in words:
            text = word.word.strip()
            if text and word.start is not None and word.end is not None and word.end > word.start:
                yield float(word.start), float(word.end), text


def transcribe_meeting(tab_path, microphone_path, *, tab_offset=0.0, microphone_offset=0.0):
    """Return ordered, timestamped words; offsets are seconds from session start."""
    prerequisites = preflight_models()
    if not prerequisites["ok"]:
        raise RuntimeError("Prepare os modelos locais e dependências: " + ", ".join(prerequisites["missing"]))
    if min(tab_offset, microphone_offset) < 0:
        raise ValueError("Os offsets de áudio não podem ser negativos.")
    whisper, diarizer = _load_local_models()
    with tempfile.TemporaryDirectory(prefix="brain-scrap-meeting-") as directory:
        tab_audio = Path(directory) / "tab.wav"
        microphone_audio = Path(directory) / "microphone.wav"
        _normalize_audio(Path(tab_path), tab_audio)
        _normalize_audio(Path(microphone_path), microphone_audio)
        turns = _diarization(diarizer, tab_audio)
        names = {}
        result = []
        for start, end, text in _words(whisper, tab_audio):
            result.append({"start": start + tab_offset, "end": end + tab_offset, "text": text,
                           "speaker": _speaker_for_word(start, end, turns, names), "source": "tab"})
        for start, end, text in _words(whisper, microphone_audio):
            result.append({"start": start + microphone_offset, "end": end + microphone_offset,
                           "text": text, "speaker": "Microfone", "source": "microphone"})
        return sorted(result, key=lambda item: (item["start"], item["end"], item["source"]))

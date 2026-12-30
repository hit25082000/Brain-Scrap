"""Meeting transcription with conservative speaker attribution.

gpt-transcribe supplies the text. Gemini supplies
time intervals only; each interval is transcribed separately so independently
generated texts are never aligned by guesswork.
"""
from __future__ import annotations

import base64
import math
from pathlib import Path
import subprocess
import tempfile

import httpx

TRANSCRIPTION_MODEL = "gpt-transcribe"
DIARIZATION_MODEL = "gemini-3.5-transcribe"
WINDOW_SECONDS = 300
MAX_UPLOAD_BYTES = 24_000_000


def _run(command):
    return subprocess.run(command, check=True, capture_output=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _duration(path):
    result = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                   "-of", "default=noprint_wrappers=1:nokey=1", str(path)])
    duration = float(result.stdout.decode("ascii").strip())
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Invalid meeting audio duration")
    return duration


def _clip(source, destination, start, duration):
    _run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{start:.6f}",
          "-i", str(source), "-t", f"{duration:.6f}", "-vn", "-ac", "1",
          "-ar", "16000", "-b:a", "64k", "-y", str(destination)])
    if not destination.is_file() or destination.stat().st_size > MAX_UPLOAD_BYTES:
        raise ValueError("Audio clip is unavailable or exceeds the upload limit")


def _post(client, api_key, audio, data):
    with audio.open("rb") as stream:
        response = client.post(
            "https://api.openai.com/v1/audio/transcriptions",
            headers={"Authorization": "Bearer " + api_key},
            data=data, files={"file": (audio.name, stream, "audio/mpeg")},
        )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Invalid transcription response")
    return payload


def _offset(value):
    if not isinstance(value, str) or not value.endswith("s"):
        raise ValueError("Invalid diarization offset")
    return float(value[:-1])


def _intervals(payload, window_length):
    if payload.get("status") != "completed" or not isinstance(payload.get("steps"), list):
        raise ValueError("Diarization did not complete")
    intervals = []
    nonempty_text = False
    for step in payload["steps"]:
        for content in step.get("content", []):
            if content.get("type") != "text":
                continue
            nonempty_text |= bool(content.get("text", "").strip())
            for word in content.get("annotations", []):
                if word.get("type") != "word_info":
                    continue
                try:
                    start, end = _offset(word["start_offset"]), _offset(word["end_offset"])
                    speaker = word["speaker"]
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("Invalid diarization segment") from exc
                if (not math.isfinite(start) or not math.isfinite(end) or
                        start < 0 or start >= window_length or end <= start or end > window_length + 1 or
                        not isinstance(speaker, str) or not speaker.strip()):
                    raise ValueError("Invalid diarization segment")
                intervals.append((start, min(end, window_length), speaker))
    if nonempty_text and not intervals:
        raise ValueError("Diarization response did not contain speaker timestamps")
    return sorted(intervals)


def _diarize(client, api_key, audio, window_length):
    data = base64.b64encode(audio.read_bytes()).decode("ascii")
    response = client.post(
        "https://generativelanguage.googleapis.com/v1beta/interactions",
        headers={"x-goog-api-key": api_key},
        json={
            "model": DIARIZATION_MODEL,
            "store": False,
            "input": [{"type": "audio", "data": data, "mime_type": "audio/mpeg"}],
            "generation_config": {"transcription_config": {"mode": {
                "type": "verbatim", "diarization_mode": "speaker",
                "timestamp_granularities": ["word"],
            }}},
        },
    )
    response.raise_for_status()
    return _intervals(response.json(), window_length)


def _overlaps_other(index, intervals):
    start, end, speaker = intervals[index]
    return any(other_speaker != speaker and other_start < end and other_end > start
               for other_index, (other_start, other_end, other_speaker) in enumerate(intervals)
               if other_index != index)


def _group_intervals(intervals):
    """Combine adjacent unambiguous turns, bounded to one minute."""
    groups = []
    for index, (start, end, speaker) in enumerate(intervals):
        ambiguous = _overlaps_other(index, intervals)
        if groups:
            previous = groups[-1]
            if (not ambiguous and not previous[3] and previous[2] == speaker and
                    0 <= start - previous[1] <= 1 and end - previous[0] <= 60):
                groups[-1] = (previous[0], end, speaker, False)
                continue
        groups.append((start, end, speaker, ambiguous))
    return groups


def transcribe_meeting(tab_path, microphone_path, api_key, *, gemini_api_key, tab_offset=0.0,
                       microphone_offset=0.0, client=None):
    """Return ordered utterances in the meeting server's existing segment format.

    Separate audio windows deliberately receive distinct speaker labels: the
    API does not promise stable speaker identities across independent calls.
    Text generation incurs one request per diarized utterance in addition to
    window-level requests. No fallback sends audio to another provider.
    """
    if not api_key:
        raise ValueError("OpenAI API key is not configured")
    if not gemini_api_key:
        raise ValueError("Gemini API key is not configured")
    if any(not math.isfinite(value) or value < 0 for value in (tab_offset, microphone_offset)):
        raise ValueError("Invalid audio offset")
    own_client = client is None
    client = client or httpx.Client(timeout=180)
    results = []
    try:
        with tempfile.TemporaryDirectory(prefix="brain-scrap-openai-") as temporary:
            root = Path(temporary)
            for source, offset, origin in (
                (Path(tab_path), tab_offset, "tab"),
                (Path(microphone_path), microphone_offset, "microphone"),
            ):
                duration = _duration(source)
                for window_index in range(math.ceil(duration / WINDOW_SECONDS)):
                    window_start = window_index * WINDOW_SECONDS
                    window_length = min(WINDOW_SECONDS, duration - window_start)
                    window = root / f"{origin}-{window_index}.mp3"
                    _clip(source, window, window_start, window_length)
                    if origin == "microphone":
                        transcript = _post(client, api_key, window, {"model": TRANSCRIPTION_MODEL})
                        text = transcript.get("text")
                        if not isinstance(text, str):
                            raise ValueError("Invalid transcription text")
                        if text.strip():
                            results.append({"start": offset + window_start, "end": offset + window_start + window_length,
                                            "text": text.strip(), "speaker": "Microfone", "source": origin})
                        continue
                    intervals = _diarize(client, gemini_api_key, window, window_length)
                    speakers = {}
                    for index, (start, end, speaker, ambiguous) in enumerate(_group_intervals(intervals)):
                        utterance = root / f"utterance-{window_index}-{index}.mp3"
                        _clip(window, utterance, start, end - start)
                        transcript = _post(client, api_key, utterance, {"model": TRANSCRIPTION_MODEL})
                        text = transcript.get("text")
                        if not isinstance(text, str):
                            raise ValueError("Invalid transcription text")
                        if not text.strip():
                            continue
                        if ambiguous:
                            label = "Inconclusivo"
                        else:
                            label = speakers.setdefault(speaker, f"Participante {len(speakers) + 1} (trecho {window_index + 1})")
                        results.append({"start": offset + window_start + start, "end": offset + window_start + end,
                                        "text": text.strip(), "speaker": label, "source": origin})
    finally:
        if own_client:
            client.close()
    return sorted(results, key=lambda item: (item["start"], item["end"], item["source"]))

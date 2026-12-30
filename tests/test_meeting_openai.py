import httpx
import pytest
import json

from brain_scrap.meeting import openai_transcribe as meeting


def diarization(segments):
    return {"status": "completed", "steps": [{"content": [{"type": "text", "text": "fala", "annotations": [
        {"type": "word_info", "start_offset": f"{start}s", "end_offset": f"{end}s", "speaker": speaker}
        for start, end, speaker in segments
    ]}]}]}


def test_uses_latest_model_for_each_unambiguous_turn_and_offsets(monkeypatch, tmp_path):
    monkeypatch.setattr(meeting, "_duration", lambda path: 10)
    monkeypatch.setattr(meeting, "_clip", lambda source, destination, start, duration: destination.write_bytes(b"audio"))
    calls = []

    def responder(request):
        body = request.read()
        calls.append(body)
        if request.url.host == "generativelanguage.googleapis.com":
            payload = json.loads(body)
            assert payload["store"] is False
            assert payload["model"] == "gemini-3.5-transcribe"
            assert payload["generation_config"]["transcription_config"]["mode"]["diarization_mode"] == "speaker"
            return httpx.Response(200, json=diarization([(1, 2, "A"), (2.5, 3, "A"), (4, 5, "B")]))
        return httpx.Response(200, json={"text": "Texto atual"})

    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        result = meeting.transcribe_meeting(tmp_path / "tab", tmp_path / "mic", "key", gemini_api_key="google-key",
                                            tab_offset=2, microphone_offset=3, client=client)

    remote = [segment for segment in result if segment["source"] == "tab"]
    assert [(item["start"], item["end"], item["speaker"]) for item in remote] == [
        (3, 5, "Participante 1 (trecho 1)"),
        (6, 7, "Participante 2 (trecho 1)"),
    ]
    assert all(item["text"] == "Texto atual" for item in result)
    assert [item["speaker"] for item in result if item["source"] == "microphone"] == ["Microfone"]
    assert len(calls) == 4
    assert sum(b"gpt-transcribe" in body for body in calls) == 3


def test_overlapping_speakers_remain_inconclusive_and_windows_are_distinct(monkeypatch, tmp_path):
    monkeypatch.setattr(meeting, "_duration", lambda path: 301 if path.name == "tab" else 1)
    monkeypatch.setattr(meeting, "_clip", lambda source, destination, start, duration: destination.write_bytes(b"audio"))

    def responder(request):
        if request.url.host == "generativelanguage.googleapis.com":
            return httpx.Response(200, json=diarization([(0, .8, "A"), (.3, .9, "B")]))
        return httpx.Response(200, json={"text": "fala"})

    with httpx.Client(transport=httpx.MockTransport(responder)) as client:
        result = meeting.transcribe_meeting(tmp_path / "tab", tmp_path / "mic", "key", gemini_api_key="google-key", client=client)
    assert all(item["speaker"] == "Inconclusivo" for item in result if item["source"] == "tab")
    assert max(item["start"] for item in result) >= 300


def test_diarization_failure_does_not_silently_drop_speakers(monkeypatch, tmp_path):
    monkeypatch.setattr(meeting, "_duration", lambda path: 10)
    monkeypatch.setattr(meeting, "_clip", lambda source, destination, start, duration: destination.write_bytes(b"audio"))
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(503))) as client:
        with pytest.raises(httpx.HTTPStatusError):
            meeting.transcribe_meeting(tmp_path / "tab", tmp_path / "mic", "key", gemini_api_key="google-key", client=client)


def test_missing_speaker_annotations_are_not_silently_accepted():
    with pytest.raises(ValueError, match="speaker timestamps"):
        meeting._intervals({"status": "completed", "steps": [{"content": [{"type": "text", "text": "spoken"}]}]}, 3)

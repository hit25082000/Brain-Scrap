import base64
import io
import json
import re
from pathlib import Path
from unittest.mock import MagicMock

import httpx
from PIL import Image
import pytest

from brain_scrap import image_gen
from brain_scrap.config import AppSettings
from brain_scrap.image_gen import (
    GeneratedImageResult,
    ImageGenError,
    copy_image_to_clipboard_windows,
    default_generated_images_dir,
    generate_image,
    normalize_aspect_ratio,
    save_image_to_obsidian,
)


def _make_image_bytes(size: tuple[int, int] = (4, 4), fmt: str = "PNG", mode: str = "RGB") -> bytes:
    color = (24, 140, 220, 180) if mode == "RGBA" else (24, 140, 220)
    img = Image.new(mode, size, color=color)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _patch_httpx_client(monkeypatch: pytest.MonkeyPatch, handler):
    """Patch image_gen.httpx.Client so generate_image uses an in-memory MockTransport."""
    real_client = httpx.Client

    def _factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(image_gen.httpx, "Client", _factory)


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate every test from real DPAPI secrets and environment API keys."""
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_DIR", str(tmp_path / "appdata"))
    for key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(key, raising=False)


def test_default_generated_images_dir_uses_data_dir(tmp_path: Path):
    expected = tmp_path / "appdata" / "generated-images"
    assert default_generated_images_dir() == expected


def test_normalize_aspect_ratio_variants():
    assert normalize_aspect_ratio("1:1") == "1:1"
    assert normalize_aspect_ratio(" 16x9 ") == "16:9"
    assert normalize_aspect_ratio("landscape") == "16:9"
    assert normalize_aspect_ratio("9/16") == "9:16"
    assert normalize_aspect_ratio("portrait") == "9:16"
    assert normalize_aspect_ratio("4:3") == "4:3"
    assert normalize_aspect_ratio("3x4") == "3:4"
    assert normalize_aspect_ratio("") == "1:1"
    assert normalize_aspect_ratio("unsupported-ratio") == "1:1"


def test_generate_image_openai_gpt_image_1_default_b64(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY", "sk-openai-fake-key")
    png_bytes = _make_image_bytes((4, 4), fmt="PNG")
    b64_png = base64.b64encode(png_bytes).decode("ascii")
    requests_seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests_seen.append((str(request.url), dict(request.headers), payload))
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "b64_json": b64_png,
                        "revised_prompt": "A crisp minimalist coffee cup on warm linen",
                    }
                ]
            },
        )

    _patch_httpx_client(monkeypatch, handler)

    out_dir = tmp_path / "out"
    result = generate_image(
        "Xícara de café minimalista: luz suave?",
        settings=AppSettings(),
        output_dir=out_dir,
    )

    assert isinstance(result, GeneratedImageResult)
    assert result.provider == "openai"
    assert result.model == image_gen.OPENAI_PRIMARY_MODEL
    assert result.prompt == "Xícara de café minimalista: luz suave?"
    assert result.revised_prompt == "A crisp minimalist coffee cup on warm linen"
    assert (result.width, result.height) == (4, 4)
    assert result.fallback_used is False
    assert result.fallback_reason is None
    assert result.path.is_absolute()
    assert result.path.parent == out_dir.resolve()
    assert result.path.is_file()
    assert re.match(r"^\d{4}-\d{2}-\d{2}_\d{6}_xicara-de-cafe-minimalista-luz-suave\.png$", result.path.name)

    with Image.open(result.path) as saved_img:
        assert saved_img.format == "PNG"
        assert saved_img.size == (4, 4)

    assert len(requests_seen) == 1
    url, headers, payload = requests_seen[0]
    assert url == "https://api.openai.com/v1/images/generations"
    assert headers["authorization"] == "Bearer sk-openai-fake-key"
    assert payload == {
        "model": image_gen.OPENAI_PRIMARY_MODEL,
        "prompt": "Xícara de café minimalista: luz suave?",
        "size": "1024x1024",
        "quality": "auto",
        "output_format": "png",
    }


def test_generate_image_openai_url_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY", "sk-openai-url-key")
    png_bytes = _make_image_bytes((6, 4), fmt="PNG")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"data": [{"url": "https://cdn.openai.test/img.png"}]})
        if str(request.url) == "https://cdn.openai.test/img.png":
            return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
        return httpx.Response(404)

    _patch_httpx_client(monkeypatch, handler)
    result = generate_image("Ilustração geométrica", output_dir=tmp_path)
    assert result.provider == "openai"
    assert result.model == image_gen.OPENAI_PRIMARY_MODEL
    assert (result.width, result.height) == (6, 4)
    assert result.path.is_file()


def test_generate_image_openai_fallback_chain_to_dalle3_on_403_org_unverified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY", "sk-openai-unverified")
    png_bytes = _make_image_bytes((4, 4), fmt="PNG")
    b64_png = base64.b64encode(png_bytes).decode("ascii")
    payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        payloads.append(payload)
        if payload["model"] != "dall-e-3":
            return httpx.Response(
                403,
                json={
                    "error": {
                        "message": f"Your organization must be verified to use the model `{payload['model']}`.",
                        "type": "invalid_request_error",
                        "code": "model_not_available",
                    }
                },
            )
        return httpx.Response(
            200,
            json={"data": [{"b64_json": b64_png, "revised_prompt": "Wide cybernetic skyline"}]},
        )

    _patch_httpx_client(monkeypatch, handler)

    result = generate_image(
        "Cidade futurista ao entardecer",
        aspect_ratio="16:9",
        allow_fallback=False,
        output_dir=tmp_path,
    )

    assert len(payloads) == 4
    assert payloads[0]["model"] == image_gen.OPENAI_PRIMARY_MODEL
    assert payloads[0]["size"] == "1536x1024"
    assert payloads[1]["model"] == image_gen.OPENAI_FALLBACK_MODEL
    assert payloads[2]["model"] == "gpt-image-1"
    assert payloads[3] == {
        "model": "dall-e-3",
        "prompt": "Cidade futurista ao entardecer",
        "size": "1792x1024",
        "response_format": "b64_json",
    }

    assert result.provider == "openai"
    assert result.model == "dall-e-3"
    assert result.revised_prompt == "Wide cybernetic skyline"
    assert result.fallback_used is True
    assert result.fallback_reason is not None
    assert image_gen.OPENAI_PRIMARY_MODEL in result.fallback_reason
    assert "dall-e-3" in result.fallback_reason
    assert (result.width, result.height) == (4, 4)


def test_generate_image_openai_failure_falls_back_to_gemini(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY", "sk-openai-fail-secret")
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_GEMINI_API_KEY", "gem-fallback-secret")
    # Use JPEG bytes to verify Gemini output is still converted and saved as a valid PNG on disk.
    jpg_bytes = _make_image_bytes((4, 4), fmt="JPEG")
    b64_jpg = base64.b64encode(jpg_bytes).decode("ascii")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((str(request.url), dict(request.headers), json.loads(request.content)))
        if "api.openai.com" in str(request.url):
            return httpx.Response(500, json={"error": {"message": "Internal server error"}})
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "Imagem gerada pelo Nano Banana"},
                                {"inlineData": {"mimeType": "image/jpeg", "data": b64_jpg}},
                            ]
                        }
                    }
                ]
            },
        )

    _patch_httpx_client(monkeypatch, handler)

    result = generate_image("Gato astronauta no espaço", aspect_ratio="9:16", output_dir=tmp_path)

    assert len(calls) == 2
    assert "api.openai.com" in calls[0][0]
    assert "generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-image:generateContent" in calls[1][0]
    assert calls[1][1]["x-goog-api-key"] == "gem-fallback-secret"
    assert calls[1][2]["generationConfig"]["imageConfig"] == {"aspectRatio": "9:16"}

    assert result.provider == "gemini"
    assert result.model == "gemini-2.5-flash-image"
    assert result.fallback_used is True
    assert result.fallback_reason is not None
    assert "openai" in result.fallback_reason.lower()
    assert "sk-openai-fail-secret" not in result.fallback_reason
    assert (result.width, result.height) == (4, 4)

    with Image.open(result.path) as saved_img:
        assert saved_img.format == "PNG"
        assert saved_img.size == (4, 4)


def test_generate_image_explicit_gemini_aspect_ratio_and_image_config_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_GEMINI_API_KEY", "gem-direct-key")
    png_bytes = _make_image_bytes((4, 4), fmt="PNG")
    b64_png = base64.b64encode(png_bytes).decode("ascii")
    payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payloads.append(body)
        if "imageConfig" in body.get("generationConfig", {}):
            return httpx.Response(
                400,
                json={"error": {"message": "Invalid JSON payload: Unknown name 'imageConfig'"}},
            )
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"inline_data": {"mime_type": "image/png", "data": b64_png}},
                            ]
                        }
                    }
                ]
            },
        )

    _patch_httpx_client(monkeypatch, handler)

    result = generate_image(
        "Montanha nevada ao amanhecer",
        provider="gemini",
        aspect_ratio=" 4x3 ",
        output_dir=tmp_path,
    )

    assert len(payloads) == 2
    assert payloads[0]["generationConfig"]["imageConfig"] == {"aspectRatio": "4:3"}
    assert "imageConfig" not in payloads[1]["generationConfig"]
    assert "4:3" in payloads[1]["contents"][0]["parts"][0]["text"]

    assert result.provider == "gemini"
    assert result.model == "gemini-2.5-flash-image"
    assert result.fallback_used is False
    assert (result.width, result.height) == (4, 4)


def test_generate_image_errors_without_keys_or_empty_prompt_and_never_leaks_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    with pytest.raises(ImageGenError, match="prompt|descrição"):
        generate_image("   ", output_dir=tmp_path)

    with pytest.raises(ImageGenError, match="OPENAI_API_KEY|GEMINI_API_KEY"):
        generate_image("Um farol na tempestade", output_dir=tmp_path)

    # Ensure API key echoed in an upstream error is redacted.
    secret = "synthetic-redaction-marker"
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_OPENAI_API_KEY", secret)

    def failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": f"Upstream echoed {secret}"}})

    _patch_httpx_client(monkeypatch, failing_handler)

    with pytest.raises(ImageGenError) as exc_info:
        generate_image("Teste erro", allow_fallback=False, output_dir=tmp_path)

    assert secret not in str(exc_info.value)


def test_save_image_to_obsidian_creates_folder_avoids_collision_and_returns_embed(tmp_path: Path):
    src = tmp_path / "2026-01-01_120000_paisagem.png"
    src.write_bytes(_make_image_bytes((4, 4), fmt="PNG"))
    vault = tmp_path / "MyVault"

    dest1, embed1 = save_image_to_obsidian(src, vault, folder="Assets")
    assert dest1 == (vault / "Assets" / src.name).resolve()
    assert dest1.is_file()
    assert embed1 == f"![[{src.name}]]"

    # Saving again must not overwrite the existing file; it adds a numeric suffix.
    dest2, embed2 = save_image_to_obsidian(src, vault, folder="Assets")
    assert dest2.name == "2026-01-01_120000_paisagem_2.png"
    assert dest2.is_file()
    assert embed2 == "![[2026-01-01_120000_paisagem_2.png]]"
    assert dest1.read_bytes() == dest2.read_bytes()


def test_copy_image_to_clipboard_windows_calls_win32_safely(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    img_path = tmp_path / "alpha.png"
    img_path.write_bytes(_make_image_bytes((4, 4), fmt="PNG", mode="RGBA"))

    fake_user32 = MagicMock()
    fake_user32.OpenClipboard.return_value = 1
    fake_user32.EmptyClipboard.return_value = 1
    fake_user32.SetClipboardData.return_value = 0x12345678
    fake_user32.CloseClipboard.return_value = 1

    fake_kernel32 = MagicMock()
    fake_kernel32.GlobalAlloc.return_value = 0x10000000
    fake_kernel32.GlobalLock.return_value = 0x20000000
    fake_kernel32.GlobalUnlock.return_value = 1

    copied = {}

    def fake_windll(name: str, use_last_error: bool = False):
        return fake_user32 if name == "user32" else fake_kernel32

    def fake_memmove(dst, src, count):
        copied["dst"] = dst
        copied["len"] = count
        copied["bytes"] = bytes(src)

    monkeypatch.setattr(image_gen.os, "name", "nt")
    monkeypatch.setattr(image_gen.ctypes, "WinDLL", fake_windll)
    monkeypatch.setattr(image_gen.ctypes, "memmove", fake_memmove)

    copy_image_to_clipboard_windows(img_path)

    fake_kernel32.GlobalAlloc.assert_called_once()
    fake_kernel32.GlobalLock.assert_called_once_with(0x10000000)
    fake_kernel32.GlobalUnlock.assert_called_once_with(0x10000000)
    fake_user32.OpenClipboard.assert_called_once_with(None)
    fake_user32.EmptyClipboard.assert_called_once()
    fake_user32.SetClipboardData.assert_called_once_with(8, 0x10000000)
    fake_user32.CloseClipboard.assert_called_once()
    fake_kernel32.GlobalFree.assert_not_called()
    # CF_DIB starts with BITMAPINFOHEADER size (40 bytes little-endian = b'(\x00\x00\x00')
    assert copied["bytes"][:4] == b"\x28\x00\x00\x00"
    assert copied["len"] == len(copied["bytes"])

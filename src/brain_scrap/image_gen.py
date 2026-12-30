"""On-demand image generation client for the F10 quick-chat popup."""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import io
import os
from pathlib import Path
import re
import shutil
import time
from typing import Iterable
import unicodedata

import httpx
from PIL import Image, UnidentifiedImageError

from .config import AppSettings, data_dir
from .secrets import SecretStore

OPENAI_IMAGES_URL = "https://api.openai.com/v1/images/generations"
OPENAI_PRIMARY_MODEL = "gpt-image-2.6-flare"
OPENAI_FALLBACK_MODEL = "gpt-image-2"
OPENAI_FALLBACK_MODELS = (OPENAI_FALLBACK_MODEL, "gpt-image-1", "dall-e-3")

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_DEFAULT_MODEL = "gemini-2.5-flash-image"

SUPPORTED_PROVIDERS = ("openai", "gemini")
SUPPORTED_ASPECT_RATIOS = ("1:1", "16:9", "9:16", "4:3", "3:4")

_ASPECT_RATIO_ALIASES = {
    "1:1": "1:1",
    "1x1": "1:1",
    "square": "1:1",
    "quadrada": "1:1",
    "quadrado": "1:1",
    "16:9": "16:9",
    "16x9": "16:9",
    "landscape": "16:9",
    "paisagem": "16:9",
    "wide": "16:9",
    "widescreen": "16:9",
    "9:16": "9:16",
    "9x16": "9:16",
    "portrait": "9:16",
    "retrato": "9:16",
    "vertical": "9:16",
    "stories": "9:16",
    "reels": "9:16",
    "4:3": "4:3",
    "4x3": "4:3",
    "3:4": "3:4",
    "3x4": "3:4",
}

_GPT_IMAGE_1_SIZES = {
    "1:1": "1024x1024",
    "16:9": "1536x1024",
    "4:3": "1536x1024",
    "9:16": "1024x1536",
    "3:4": "1024x1536",
}

_DALL_E_3_SIZES = {
    "1:1": "1024x1024",
    "16:9": "1792x1024",
    "4:3": "1792x1024",
    "9:16": "1024x1792",
    "3:4": "1024x1792",
}

_PROVIDER_SECRET_NAMES = {
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
}

_PROVIDER_ALIASES = {
    "openai": "openai",
    "gpt-image": "openai",
    "gpt-image-1": "openai",
    "gpt-image-2": "openai",
    "gpt-image-2.6-flare": "openai",
    "gpt-image-2.6-sunburst": "openai",
    "dall-e": "openai",
    "dall-e-3": "openai",
    "gemini": "gemini",
    "google": "gemini",
    "nano-banana": "gemini",
    "nanobanana": "gemini",
}

_WINDOWS_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}

_CF_DIB = 8
_GMEM_MOVEABLE = 0x0002


class ImageGenError(Exception):
    """User-friendly error safe to display in the UI without exposing secrets."""


@dataclass
class GeneratedImageResult:
    path: Path
    provider: str
    model: str
    prompt: str
    revised_prompt: str | None
    width: int
    height: int
    fallback_used: bool = False
    fallback_reason: str | None = None


def default_generated_images_dir() -> Path:
    """Return the default directory for generated images (%APPDATA%\\Brain-Scrap Community\\generated-images)."""
    return data_dir() / "generated-images"


def normalize_aspect_ratio(aspect_ratio: str | None) -> str:
    """Normalize an aspect ratio string to one of SUPPORTED_ASPECT_RATIOS."""
    if not aspect_ratio:
        return "1:1"
    cleaned = re.sub(r"\s+", "", str(aspect_ratio).strip().lower()).replace("/", ":")
    if cleaned in _ASPECT_RATIO_ALIASES:
        return _ASPECT_RATIO_ALIASES[cleaned]
    if cleaned in SUPPORTED_ASPECT_RATIOS:
        return cleaned
    return "1:1"


def _normalize_provider(provider: str | None) -> str | None:
    if provider is None:
        return None
    cleaned = str(provider).strip().lower()
    if not cleaned:
        return None
    if cleaned in _PROVIDER_ALIASES:
        return _PROVIDER_ALIASES[cleaned]
    raise ImageGenError(f"Provedor de imagem não suportado: '{provider}'. Use 'openai' ou 'gemini'.")


def _resolve_default_provider(settings: AppSettings | None) -> str:
    if settings is not None:
        for candidate in (
            getattr(getattr(settings, "image_gen", None), "provider", None),
            getattr(getattr(settings, "desktop", None), "quick_chat_image_provider", None),
            getattr(getattr(settings, "desktop", None), "image_provider", None),
        ):
            if candidate:
                normalized = _PROVIDER_ALIASES.get(str(candidate).strip().lower())
                if normalized in SUPPORTED_PROVIDERS:
                    return normalized
    return "openai"


def _resolve_secret(secrets: SecretStore | None, name: str) -> str:
    if secrets is not None:
        try:
            return (secrets.get_secret(name) or "").strip()
        except Exception:
            return ""
    value = os.environ.get("BRAIN_SCRAP_COMMUNITY_" + name) or (os.environ.get("BRAIN_SCRAP_COMMUNITY_" + "GOOGLE_API_KEY") if name == "GEMINI_API_KEY" else "")
    return (value or "").strip()


def _redact_secrets(message: str, secret_values: Iterable[str]) -> str:
    sanitized = str(message)
    for secret in secret_values:
        if secret and len(secret) >= 4 and secret in sanitized:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    return sanitized


def _slugify_prompt(prompt: str, max_len: int = 40) -> str:
    normalized = unicodedata.normalize("NFKD", prompt or "")
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    slug = slug[:max_len].strip("-")
    if not slug or slug in _WINDOWS_RESERVED_NAMES:
        return "imagem"
    return slug


def _unique_output_path(directory: Path, prompt: str, now: datetime | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y-%m-%d_%H%M%S")
    slug = _slugify_prompt(prompt)
    base_name = f"{stamp}_{slug}"
    candidate = directory / f"{base_name}.png"
    counter = 2
    while candidate.exists():
        candidate = directory / f"{base_name}_{counter}.png"
        counter += 1
    return candidate.resolve()


def _save_png_bytes(raw_bytes: bytes, output_path: Path) -> tuple[int, int]:
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.load()
            width, height = img.size
            output_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(output_path, format="PNG")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        if output_path.exists():
            try:
                output_path.unlink()
            except OSError:
                pass
        raise ImageGenError("A resposta do provedor não continha uma imagem válida.") from exc
    return int(width), int(height)


def _extract_error_details(response: httpx.Response) -> tuple[str, str, str]:
    """Return (message, code, err_type) safely extracted from an HTTP error response."""
    code = ""
    err_type = ""
    message = ""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or "")
                code = str(err.get("code") or "")
                err_type = str(err.get("type") or err.get("status") or "")
            elif isinstance(err, str):
                message = err
    except Exception:
        pass
    if not message:
        message = (response.text or "").strip()[:300]
    return message, code, err_type


def _should_fallback_openai_model(status_code: int, message: str, code: str, err_type: str) -> bool:
    if status_code not in (400, 403, 404):
        return False
    combined = f"{code} {err_type} {message}".lower()
    if "invalid_api_key" in combined or "incorrect api key" in combined:
        return False
    if status_code in (403, 404):
        return True
    indicators = (
        "verify",
        "verified",
        "organization",
        "organisation",
        "model_not_found",
        "does not exist",
        "not available",
        "unavailable",
        "not found",
        "permission",
        "access",
        "forbidden",
        "not allowed",
        "not enabled",
        "unsupported",
        "invalid model",
        "output_format",
        "gpt-image",
    )
    return any(token in combined for token in indicators)


def _decode_openai_image_item(client: httpx.Client, item: dict) -> tuple[bytes, str | None]:
    b64_data = item.get("b64_json")
    revised_prompt = item.get("revised_prompt")
    revised = str(revised_prompt).strip() if revised_prompt else None

    if b64_data:
        try:
            raw_bytes = base64.b64decode(b64_data)
        except (ValueError, TypeError) as exc:
            raise ImageGenError("Não foi possível decodificar a imagem retornada pela OpenAI.") from exc
        return raw_bytes, revised

    image_url = item.get("url")
    if image_url:
        download = client.get(str(image_url))
        download.raise_for_status()
        return download.content, revised

    raise ImageGenError("A OpenAI não retornou dados de imagem na resposta.")


def _build_openai_payload(model: str, prompt: str, aspect_ratio: str) -> dict[str, str]:
    if model == "dall-e-3":
        return {
            "model": model,
            "prompt": prompt,
            "size": _DALL_E_3_SIZES[aspect_ratio],
            "response_format": "b64_json",
        }
    return {
        "model": model,
        "prompt": prompt,
        "size": _GPT_IMAGE_1_SIZES[aspect_ratio],
        "quality": "auto",
        "output_format": "png",
    }


def _generate_openai(
    client: httpx.Client,
    prompt: str,
    api_key: str,
    aspect_ratio: str,
    output_dir: Path,
) -> GeneratedImageResult:
    headers = {"Authorization": f"Bearer {api_key}"}

    candidates: list[str] = []
    for candidate in (OPENAI_PRIMARY_MODEL, *OPENAI_FALLBACK_MODELS):
        if candidate not in candidates:
            candidates.append(candidate)

    response: httpx.Response | None = None
    used_model = OPENAI_PRIMARY_MODEL
    fallback_used = False
    fallback_reason: str | None = None
    first_error_msg = ""
    first_error_status = 0

    for idx, model in enumerate(candidates):
        resp = client.post(
            OPENAI_IMAGES_URL,
            headers=headers,
            json=_build_openai_payload(model, prompt, aspect_ratio),
        )
        if resp.status_code < 400:
            response = resp
            used_model = model
            if idx > 0:
                fallback_used = True
                reason_snippet = first_error_msg or f"HTTP {first_error_status}"
                fallback_reason = (
                    f"{OPENAI_PRIMARY_MODEL} indisponível ({reason_snippet}); usado {used_model}."
                )
            break

        msg, code, err_type = _extract_error_details(resp)
        if idx == 0:
            first_error_msg = msg
            first_error_status = resp.status_code
        has_next = idx + 1 < len(candidates)
        if has_next and _should_fallback_openai_model(resp.status_code, msg, code, err_type):
            continue
        raise _openai_http_error(resp.status_code, msg)

    assert response is not None

    payload = response.json()
    data_items = payload.get("data") if isinstance(payload, dict) else None
    if not data_items or not isinstance(data_items, list) or not isinstance(data_items[0], dict):
        raise ImageGenError("A OpenAI retornou uma resposta inesperada sem imagem.")

    raw_bytes, revised_prompt = _decode_openai_image_item(client, data_items[0])
    target_path = _unique_output_path(output_dir, prompt)
    width, height = _save_png_bytes(raw_bytes, target_path)

    return GeneratedImageResult(
        path=target_path,
        provider="openai",
        model=used_model,
        prompt=prompt,
        revised_prompt=revised_prompt,
        width=width,
        height=height,
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
    )


def _openai_http_error(status_code: int, detail: str) -> ImageGenError:
    if status_code in (401, 403):
        return ImageGenError("Confira a chave OPENAI_API_KEY configurada em Settings & Keys.")
    if status_code == 429:
        return ImageGenError("Limite ou cota da API da OpenAI atingido. Tente novamente em instantes.")
    if detail:
        return ImageGenError(f"Erro na API da OpenAI (HTTP {status_code}): {detail}")
    return ImageGenError(f"Erro na API da OpenAI (HTTP {status_code}).")


def _is_gemini_image_config_error(status_code: int, message: str) -> bool:
    if status_code != 400:
        return False
    lower = message.lower()
    return any(token in lower for token in ("imageconfig", "image_config", "aspectratio", "aspect_ratio", "unknown name"))


def _gemini_http_error(status_code: int, detail: str) -> ImageGenError:
    if status_code in (401, 403):
        return ImageGenError("Confira a chave GEMINI_API_KEY configurada em Settings & Keys.")
    if status_code == 429:
        return ImageGenError("Limite ou cota da API do Gemini atingido. Tente novamente em instantes.")
    if detail:
        return ImageGenError(f"Erro na API do Gemini (HTTP {status_code}): {detail}")
    return ImageGenError(f"Erro na API do Gemini (HTTP {status_code}).")


def _generate_gemini(
    client: httpx.Client,
    prompt: str,
    api_key: str,
    aspect_ratio: str,
    output_dir: Path,
    model: str = GEMINI_DEFAULT_MODEL,
) -> GeneratedImageResult:
    url = f"{GEMINI_BASE_URL}/models/{model}:generateContent"
    headers = {"x-goog-api-key": api_key}

    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseModalities": ["TEXT", "IMAGE"],
            "imageConfig": {"aspectRatio": aspect_ratio},
        },
    }

    response = client.post(url, headers=headers, json=body)
    if response.status_code >= 400:
        msg, _, _ = _extract_error_details(response)
        if _is_gemini_image_config_error(response.status_code, msg):
            retry_prompt = f"{prompt}\n\nAspect ratio: {aspect_ratio}"
            retry_body = {
                "contents": [{"parts": [{"text": retry_prompt}]}],
                "generationConfig": {
                    "responseModalities": ["TEXT", "IMAGE"],
                },
            }
            response = client.post(url, headers=headers, json=retry_body)
            if response.status_code >= 400:
                retry_msg, _, _ = _extract_error_details(response)
                raise _gemini_http_error(response.status_code, retry_msg)
        else:
            raise _gemini_http_error(response.status_code, msg)

    payload = response.json()
    candidates = payload.get("candidates") if isinstance(payload, dict) else None
    if not candidates or not isinstance(candidates, list):
        raise ImageGenError("O Gemini não retornou candidatos para este prompt.")

    raw_b64: str | None = None
    text_parts: list[str] = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        content = candidate.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and inline.get("data") and raw_b64 is None:
                raw_b64 = str(inline["data"])
            elif isinstance(part.get("text"), str) and part["text"].strip():
                text_parts.append(part["text"].strip())

    if not raw_b64:
        raise ImageGenError("O Gemini não retornou nenhuma imagem para este prompt.")

    try:
        raw_bytes = base64.b64decode(raw_b64)
    except (ValueError, TypeError) as exc:
        raise ImageGenError("Não foi possível decodificar a imagem retornada pelo Gemini.") from exc

    target_path = _unique_output_path(output_dir, prompt)
    width, height = _save_png_bytes(raw_bytes, target_path)
    revised_prompt = "\n".join(text_parts).strip() or None

    return GeneratedImageResult(
        path=target_path,
        provider="gemini",
        model=model,
        prompt=prompt,
        revised_prompt=revised_prompt,
        width=width,
        height=height,
        fallback_used=False,
        fallback_reason=None,
    )


def _run_provider(
    client: httpx.Client,
    provider: str,
    prompt: str,
    api_key: str,
    aspect_ratio: str,
    output_dir: Path,
) -> GeneratedImageResult:
    try:
        if provider == "openai":
            return _generate_openai(client, prompt, api_key, aspect_ratio, output_dir)
        return _generate_gemini(client, prompt, api_key, aspect_ratio, output_dir)
    except ImageGenError:
        raise
    except httpx.TimeoutException as exc:
        raise ImageGenError(f"O provedor {provider} demorou demais para gerar a imagem.") from exc
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise ImageGenError(f"Falha ao comunicar com o provedor {provider} para gerar a imagem.") from exc


def generate_image(
    prompt: str,
    *,
    settings: AppSettings | None = None,
    provider: str | None = None,
    aspect_ratio: str = "1:1",
    allow_fallback: bool = True,
    output_dir: Path | None = None,
    timeout: float = 90.0,
    secrets: SecretStore | None = None,
    client: httpx.Client | None = None,
) -> GeneratedImageResult:
    """Generate an image on demand via OpenAI (default) or Gemini with optional fallback."""
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        raise ImageGenError("Digite uma descrição (prompt) para gerar a imagem.")

    cfg = settings if settings is not None else AppSettings.load()
    sec = secrets if secrets is not None else SecretStore()

    primary_provider = _normalize_provider(provider) or _resolve_default_provider(cfg)
    secondary_provider = "gemini" if primary_provider == "openai" else "openai"
    normalized_ratio = normalize_aspect_ratio(aspect_ratio)
    target_dir = Path(output_dir) if output_dir is not None else default_generated_images_dir()

    keys = {
        "openai": _resolve_secret(sec, _PROVIDER_SECRET_NAMES["openai"]),
        "gemini": _resolve_secret(sec, _PROVIDER_SECRET_NAMES["gemini"]),
    }
    secret_values = tuple(v for v in keys.values() if v)

    primary_key = keys[primary_provider]
    secondary_key = keys[secondary_provider]

    if not primary_key:
        if allow_fallback and secondary_key:
            fallback_reason = (
                f"Chave {_PROVIDER_SECRET_NAMES[primary_provider]} não configurada; "
                f"usando {secondary_provider}."
            )
            try:
                result = _execute_with_client(
                    client,
                    timeout,
                    lambda http_client: _run_provider(
                        http_client,
                        secondary_provider,
                        clean_prompt,
                        secondary_key,
                        normalized_ratio,
                        target_dir,
                    ),
                )
            except ImageGenError as exc:
                raise ImageGenError(_redact_secrets(str(exc), secret_values)) from exc
            result.fallback_used = True
            result.fallback_reason = fallback_reason
            return result
        raise ImageGenError(
            "Configure OPENAI_API_KEY ou GEMINI_API_KEY em Settings & Keys para gerar imagens."
        )

    try:
        return _execute_with_client(
            client,
            timeout,
            lambda http_client: _run_provider(
                http_client,
                primary_provider,
                clean_prompt,
                primary_key,
                normalized_ratio,
                target_dir,
            ),
        )
    except ImageGenError as primary_exc:
        sanitized_primary = _redact_secrets(str(primary_exc), secret_values)
        if allow_fallback and secondary_key:
            try:
                result = _execute_with_client(
                    client,
                    timeout,
                    lambda http_client: _run_provider(
                        http_client,
                        secondary_provider,
                        clean_prompt,
                        secondary_key,
                        normalized_ratio,
                        target_dir,
                    ),
                )
            except ImageGenError as secondary_exc:
                sanitized_secondary = _redact_secrets(str(secondary_exc), secret_values)
                raise ImageGenError(
                    f"Falha ao gerar imagem em {primary_provider} ({sanitized_primary}) "
                    f"e no fallback {secondary_provider} ({sanitized_secondary})."
                ) from secondary_exc
            result.fallback_used = True
            result.fallback_reason = (
                f"Falha em {primary_provider} ({sanitized_primary}); usado {secondary_provider}."
            )
            return result
        raise ImageGenError(sanitized_primary) from primary_exc


def _execute_with_client(
    client: httpx.Client | None,
    timeout: float,
    fn,
) -> GeneratedImageResult:
    if client is not None:
        return fn(client)
    with httpx.Client(timeout=timeout) as http_client:
        return fn(http_client)


def save_image_to_obsidian(
    image_path: Path,
    vault_path: Path,
    folder: str = "Assets",
) -> tuple[Path, str]:
    """Copy a generated PNG into the Obsidian vault and return (absolute_path, wiki_embed)."""
    src = Path(image_path)
    if not src.is_file():
        raise FileNotFoundError(f"Imagem não encontrada: {src}")

    vault = Path(vault_path)
    clean_folder = (folder or "").strip().strip("/\\")
    dest_dir = (vault / clean_folder) if clean_folder else vault
    dest_dir.mkdir(parents=True, exist_ok=True)

    stem = src.stem or "imagem"
    suffix = src.suffix or ".png"
    candidate = dest_dir / f"{stem}{suffix}"
    counter = 2
    while candidate.exists():
        candidate = dest_dir / f"{stem}_{counter}{suffix}"
        counter += 1

    shutil.copy2(src, candidate)
    resolved = candidate.resolve()
    return resolved, f"![[{resolved.name}]]"


def copy_image_to_clipboard_windows(image_path: Path) -> None:
    """Copy an image file to the Windows clipboard as CF_DIB (64-bit safe ctypes)."""
    if os.name != "nt":
        raise OSError("Copiar imagem para a área de transferência só é suportado no Windows.")

    src = Path(image_path)
    if not src.is_file():
        raise FileNotFoundError(f"Imagem não encontrada: {src}")

    with Image.open(src) as img:
        img.load()
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[-1])
            rgb_img = background
        else:
            rgb_img = img.convert("RGB")

        buffer = io.BytesIO()
        rgb_img.save(buffer, format="BMP")
        bmp_data = buffer.getvalue()

    if len(bmp_data) <= 14:
        raise ImageGenError("Não foi possível converter a imagem para o formato da área de transferência.")
    dib_data = bmp_data[14:]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    hglobal = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(dib_data))
    if not hglobal:
        raise ctypes.WinError(ctypes.get_last_error())

    locked_ptr = kernel32.GlobalLock(hglobal)
    if not locked_ptr:
        err = ctypes.get_last_error()
        kernel32.GlobalFree(hglobal)
        raise ctypes.WinError(err)

    try:
        ctypes.memmove(locked_ptr, dib_data, len(dib_data))
    finally:
        kernel32.GlobalUnlock(hglobal)

    opened = False
    last_err = 0
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
        last_err = ctypes.get_last_error()
        time.sleep(0.02)

    if not opened:
        kernel32.GlobalFree(hglobal)
        raise ctypes.WinError(last_err)

    try:
        if not user32.EmptyClipboard():
            err = ctypes.get_last_error()
            kernel32.GlobalFree(hglobal)
            raise ctypes.WinError(err)
        if not user32.SetClipboardData(_CF_DIB, hglobal):
            err = ctypes.get_last_error()
            kernel32.GlobalFree(hglobal)
            raise ctypes.WinError(err)
        # Ownership of hglobal transfers to Windows on successful SetClipboardData.
    finally:
        user32.CloseClipboard()

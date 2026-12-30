"""Fast multi-turn AI chat client for the F10 quick-chat popup."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from typing import Any, Callable

import httpx
from PIL import Image, ImageOps

from . import image_gen
from .config import AppSettings
from .obsidian_rag import ObsidianVaultRAG, SyncStats, default_vault_rag_db_path
from .secrets import SecretStore
from .speciality_privacy import POLICY_VERSION
from .translation import TranslationError, _codex

PROVIDER_BASE_URLS = {
    'openai': 'https://api.openai.com/v1',
    'groq': 'https://api.groq.com/openai/v1',
    'openrouter': 'https://openrouter.ai/api/v1',
    'ollama': 'http://localhost:11434/v1',
    'gemini': 'https://generativelanguage.googleapis.com/v1beta',
}

PROVIDER_SECRET_NAMES = {
    'openai': 'OPENAI_API_KEY',
    'groq': 'GROQ_API_KEY',
    'openrouter': 'OPENROUTER_API_KEY',
    'gemini': 'GEMINI_API_KEY',
}

FALLBACK_MODELS = {
    'openai': 'gpt-4o-mini',
    'gemini': 'gemini-2.0-flash',
    'groq': 'llama-3.3-70b-versatile',
    'openrouter': 'openai/gpt-4o-mini',
    'ollama': 'llama3.2',
}

FALLBACK_ORDER = ('openai', 'gemini', 'groq', 'openrouter')

MAX_HISTORY_MESSAGES = 24
MAX_TOOL_ROUNDS = 6
MAX_INPUT_IMAGES_PER_MESSAGE = 4
MAX_INPUT_IMAGE_DIMENSION = 1600
MAX_INPUT_IMAGE_PNG_BYTES = 1_500_000

_SYSTEM_PROMPT = (
    'Você é um assistente rápido, claro e prestativo integrado ao Brain-Scrap. '
    'Responda em português do Brasil por padrão, acompanhando o idioma da pergunta se o usuário '
    'escrever em outro idioma. Seja direto, objetivo e fácil de ler, sem enrolação.'
)

_OBSIDIAN_SYSTEM_GUIDANCE = (
    'Você tem acesso sob demanda às notas do Obsidian do usuário usando `search_obsidian_notes`, '
    '`read_obsidian_note` e `get_obsidian_note_links`. '
    'Use `search_obsidian_notes` para buscar por termos, pasta, tag, período '
    '(`modified_after`, `modified_before`, `created_after`, `created_before`) e ordenação '
    '(`sort_by: "relevance" | "recent"` — pode omitir `query` para listar notas recentes), '
    'recebendo datas e resumo de conexões de cada nota. '
    'Use `read_obsidian_note` para ler o conteúdo sob demanda junto com `created_at`, `modified_at`, '
    '`outgoing_links` e `backlinks`. '
    'Use `get_obsidian_note_links` para explorar rapidamente o grafo de conexões (links de saída, '
    'backlinks e opcionalmente 2º grau com `include_2hop`) de uma nota sem carregar textos inteiros. '
    'Consulte o Obsidian apenas quando a pergunta envolver notas, projetos, ideias, reuniões ou '
    'contexto pessoal do usuário, mantendo o contexto enxuto. '
    'Sempre cite os títulos das notas usadas quando responder com base no Obsidian.'
)

_IMAGE_SYSTEM_GUIDANCE = (
    'Você pode criar imagens usando `generate_image` quando o usuário pedir para gerar, desenhar '
    'ou criar uma imagem, ilustração, capa ou visual. Após gerar a imagem, responda de forma curta, '
    'pois a imagem já aparece automaticamente na tela do usuário.'
)

_FINAL_SYNTHESIS_PROMPT = (
    'Com base nas informações já obtidas pelas ferramentas acima, formule agora sua resposta final '
    'ao usuário de forma clara e direta, sem chamar novas ferramentas.'
)

_RAG_INDEX_CACHE: dict[tuple[str, str], ObsidianVaultRAG] = {}
_RAG_INDEX_CACHE_LOCK = threading.Lock()


class QuickChatError(Exception):
    """User-friendly Portuguese error safe to display in the quick-chat window."""


@dataclass
class QuickChatCitation:
    path: str
    title: str
    heading: str = ''
    obsidian_uri: str = ''
    created_at: str = ''
    modified_at: str = ''


@dataclass
class QuickChatImage:
    path: str
    provider: str
    model: str
    prompt: str
    revised_prompt: str | None = None
    width: int = 0
    height: int = 0
    fallback_used: bool = False


@dataclass
class QuickChatResponse:
    text: str
    citations: list[QuickChatCitation] = field(default_factory=list)
    images: list[QuickChatImage] = field(default_factory=list)
    tool_events: list[str] = field(default_factory=list)


def _get_secret(secrets: SecretStore | None, name: str) -> str:
    if secrets is not None:
        try:
            return (secrets.get_secret(name) or '').strip()
        except Exception:
            return ''
    value = os.environ.get('BRAIN_SCRAP_COMMUNITY_' + name) or (os.environ.get('BRAIN_SCRAP_COMMUNITY_GOOGLE_API_KEY') if name == 'GEMINI_API_KEY' else '')
    return (value or '').strip()


def _codex_available() -> bool:
    try:
        status = _codex('login', 'status', stdin=subprocess.DEVNULL, timeout=5)
        return status.returncode == 0 and b'logged in using chatgpt' in (status.stdout + status.stderr).lower()
    except (TranslationError, OSError, subprocess.SubprocessError):
        return False


def resolve_quick_chat_provider(
    settings: AppSettings,
    secrets: SecretStore | None,
    *,
    allow_codex: bool = True,
) -> tuple[str, str, str] | None:
    """Resolve (provider, model, api_key) using configured formatter first, then available fallbacks."""
    config = settings.formatter
    preferred = (config.provider or '').strip().lower()
    if preferred in PROVIDER_BASE_URLS:
        if preferred == 'ollama':
            model = config.model.strip() or FALLBACK_MODELS['ollama']
            return ('ollama', model, '')
        key = _get_secret(secrets, PROVIDER_SECRET_NAMES[preferred])
        if key:
            model = (
                (config.decision_model.strip() or config.model.strip() or FALLBACK_MODELS['openai'])
                if preferred == 'openai'
                else (config.model.strip() or FALLBACK_MODELS[preferred])
            )
            return (preferred, model, key)

    for candidate in FALLBACK_ORDER:
        if candidate == preferred:
            continue
        key = _get_secret(secrets, PROVIDER_SECRET_NAMES[candidate])
        if key:
            return (candidate, FALLBACK_MODELS[candidate], key)

    if allow_codex and settings.desktop.translation_provider == 'chatgpt' and _codex_available():
        return ('chatgpt', 'gpt-6-luna', '')

    return None


def active_provider_label(settings: AppSettings | None = None, secrets: SecretStore | None = None) -> str:
    cfg = settings if settings is not None else AppSettings.load()
    sec = secrets if secrets is not None else SecretStore()
    resolved = resolve_quick_chat_provider(cfg, sec, allow_codex=False)
    if resolved:
        provider, model, _ = resolved
        names = {'openai': 'OpenAI', 'gemini': 'Gemini', 'groq': 'Groq', 'openrouter': 'OpenRouter', 'ollama': 'Ollama'}
        return f'{names.get(provider, provider)} · {model}'
    if cfg.desktop.translation_provider == 'chatgpt':
        return 'ChatGPT'
    return ''


def encode_input_image(
    source: Image.Image | Path | str | bytes,
    *,
    name: str = '',
    max_dim: int = MAX_INPUT_IMAGE_DIMENSION,
) -> dict[str, Any]:
    """Normalize and base64-encode a pasted/attached image for multimodal chat APIs."""
    source_path = ''
    if isinstance(source, Image.Image):
        img = source.copy()
    elif isinstance(source, (bytes, bytearray)):
        with Image.open(io.BytesIO(source)) as opened:
            opened.load()
            img = opened.copy()
    else:
        path = Path(source)
        source_path = str(path)
        if not name:
            name = path.name
        with Image.open(path) as opened:
            opened.load()
            img = opened.copy()

    try:
        img = ImageOps.exif_transpose(img)
    except Exception:
        pass

    width, height = img.size
    if width <= 0 or height <= 0:
        raise QuickChatError('A imagem anexada está vazia ou inválida.')

    if max(width, height) > max_dim:
        scale = max_dim / max(width, height)
        new_w = max(1, int(round(width * scale)))
        new_h = max(1, int(round(height * scale)))
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        width, height = img.size

    if img.mode not in ('RGB', 'RGBA'):
        img = img.convert('RGBA' if 'A' in img.getbands() else 'RGB')

    buf = io.BytesIO()
    img.save(buf, format='PNG', optimize=True)
    raw_bytes = buf.getvalue()
    mime_type = 'image/png'

    if len(raw_bytes) > MAX_INPUT_IMAGE_PNG_BYTES:
        rgb = Image.new('RGB', img.size, (24, 23, 31))
        if img.mode == 'RGBA':
            rgb.paste(img, mask=img.getchannel('A'))
        else:
            rgb.paste(img)
        jpg_buf = io.BytesIO()
        rgb.save(jpg_buf, format='JPEG', quality=88, optimize=True)
        raw_bytes = jpg_buf.getvalue()
        mime_type = 'image/jpeg'

    encoded: dict[str, Any] = {
        'mime_type': mime_type,
        'data_b64': base64.b64encode(raw_bytes).decode('ascii'),
        'width': width,
        'height': height,
    }
    if name:
        encoded['name'] = name
    if source_path:
        encoded['path'] = source_path
    return encoded


def _normalize_input_images(raw_images: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_images, list):
        return []
    normalized: list[dict[str, Any]] = []
    for item in raw_images[:MAX_INPUT_IMAGES_PER_MESSAGE]:
        if isinstance(item, dict):
            mime = str(item.get('mime_type') or 'image/png').strip() or 'image/png'
            data_b64 = str(item.get('data_b64') or '').strip()
            if data_b64:
                entry: dict[str, Any] = {'mime_type': mime, 'data_b64': data_b64}
                if item.get('width'):
                    entry['width'] = int(item['width'])
                if item.get('height'):
                    entry['height'] = int(item['height'])
                if item.get('name'):
                    entry['name'] = str(item['name'])
                normalized.append(entry)
            elif item.get('path'):
                normalized.append(encode_input_image(Path(str(item['path']))))
        elif isinstance(item, (Image.Image, Path, str, bytes, bytearray)):
            normalized.append(encode_input_image(item))
    return normalized


def _normalize_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get('role') or '').strip().lower()
        if role == 'assistant' and item.get('privacy_version') != POLICY_VERSION:
            # Older replies may include private vault context.
            cleaned.clear()
            continue
        content = str(item.get('content') or '').strip()
        images = _normalize_input_images(item.get('images')) if role == 'user' else []
        if role in ('user', 'assistant') and (content or images):
            if role == 'user' and images:
                prompt_text = content or ('Analise esta imagem.' if len(images) == 1 else 'Analise estas imagens.')
                cleaned.append({'role': role, 'content': prompt_text, 'images': images})
            else:
                cleaned.append({'role': role, 'content': content})
    if not cleaned or cleaned[-1]['role'] != 'user':
        raise QuickChatError('Digite uma mensagem ou cole uma imagem para conversar com a IA.')
    return cleaned[-MAX_HISTORY_MESSAGES:]


def _emit_status(on_status: Callable[[str], None] | None, message: str) -> None:
    if on_status is None:
        return
    try:
        on_status(message)
    except Exception:
        pass


def _redact_secrets(message: str, secrets_values: tuple[str, ...]) -> str:
    sanitized = str(message)
    for secret in secrets_values:
        if secret and len(secret) >= 4 and secret in sanitized:
            sanitized = sanitized.replace(secret, '[REDACTED]')
    return sanitized


def _get_obsidian_rag_index(
    settings: AppSettings,
    secrets: SecretStore | None = None,
    *,
    db_path: Path | None = None,
) -> ObsidianVaultRAG:
    raw_vault = (settings.obsidian.vault_path or '').strip()
    if not raw_vault:
        raise QuickChatError('Pasta do vault do Obsidian não configurada.')
    vault_path = Path(raw_vault).resolve()
    resolved_db = (Path(db_path) if db_path is not None else default_vault_rag_db_path()).resolve()
    cache_key = (str(vault_path), str(resolved_db))
    with _RAG_INDEX_CACHE_LOCK:
        cached = _RAG_INDEX_CACHE.get(cache_key)
        if cached is None:
            cached = ObsidianVaultRAG(vault_path=vault_path, db_path=resolved_db, secrets=secrets)
            _RAG_INDEX_CACHE[cache_key] = cached
        return cached


def sync_obsidian_rag_index(
    settings: AppSettings | None = None,
    *,
    embed: bool = True,
    on_progress: Callable[[str], None] | None = None,
    secrets: SecretStore | None = None,
    db_path: Path | None = None,
    rag_index: ObsidianVaultRAG | None = None,
) -> SyncStats:
    """Sync the cached Obsidian RAG index on demand."""
    if rag_index is not None:
        index = rag_index
    else:
        cfg = settings if settings is not None else AppSettings.load()
        sec = secrets if secrets is not None else SecretStore()
        index = _get_obsidian_rag_index(cfg, sec, db_path=db_path)
    return index.sync_index(embed=embed, on_progress=on_progress)


def _obsidian_tools_available(settings: AppSettings, rag_index: ObsidianVaultRAG | None) -> bool:
    if rag_index is not None:
        return True
    if not settings.desktop.quick_chat_obsidian_rag_enabled:
        return False
    raw_vault = (settings.obsidian.vault_path or '').strip()
    return bool(raw_vault) and Path(raw_vault).is_dir()


def _build_system_prompt(*, include_obsidian: bool, include_image_gen: bool) -> str:
    parts = [_SYSTEM_PROMPT]
    if include_obsidian or include_image_gen:
        today = datetime.now().strftime('%Y-%m-%d')
        parts.append(f'Data atual: {today}.')
    if include_obsidian:
        parts.append(_OBSIDIAN_SYSTEM_GUIDANCE)
    if include_image_gen:
        parts.append(_IMAGE_SYSTEM_GUIDANCE)
    return '\n\n'.join(parts)


def _build_tool_specs(*, include_obsidian: bool, include_image_gen: bool) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    if include_obsidian:
        specs.append({
            'name': 'search_obsidian_notes',
            'description': (
                'Busca híbrida (palavras-chave + semântica) ou listagem cronológica sob demanda nas notas '
                'do vault do Obsidian. Suporta filtros por pasta, tag e período (criação/modificação), '
                'ordenação por relevância ou mais recentes, e já retorna datas e resumo de conexões.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'query': {
                        'type': 'string',
                        'description': (
                            'Termos, assunto, projeto, pessoa ou ideia a buscar nas notas. '
                            'Pode ser omitido ou vazio ao listar notas recentes por data/pasta/tag com sort_by="recent".'
                        ),
                    },
                    'folder': {
                        'type': 'string',
                        'description': 'Pasta opcional do vault para filtrar (ex: "Projects", "Domain", "Thoughts", "Ω").',
                    },
                    'tag': {
                        'type': 'string',
                        'description': 'Tag opcional para filtrar notas (com ou sem #).',
                    },
                    'limit': {
                        'type': 'integer',
                        'description': 'Quantidade máxima de trechos retornados (padrão 5, máximo 10).',
                        'minimum': 1,
                        'maximum': 10,
                    },
                    'modified_after': {
                        'type': 'string',
                        'description': 'Filtra notas modificadas a partir desta data inclusiva (YYYY-MM-DD).',
                    },
                    'modified_before': {
                        'type': 'string',
                        'description': 'Filtra notas modificadas até esta data inclusiva (YYYY-MM-DD).',
                    },
                    'created_after': {
                        'type': 'string',
                        'description': 'Filtra notas criadas a partir desta data inclusiva (YYYY-MM-DD).',
                    },
                    'created_before': {
                        'type': 'string',
                        'description': 'Filtra notas criadas até esta data inclusiva (YYYY-MM-DD).',
                    },
                    'sort_by': {
                        'type': 'string',
                        'enum': ['relevance', 'recent'],
                        'description': 'Ordenação dos resultados: "relevance" (padrão) ou "recent" (mais recentes primeiro).',
                    },
                },
            },
        })
        specs.append({
            'name': 'read_obsidian_note',
            'description': (
                'Lê o conteúdo de uma nota específica (ou de uma seção/heading) do Obsidian sob demanda '
                'junto com datas (created_at, modified_at), links de saída (outgoing_links) e backlinks.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {
                        'type': 'string',
                        'description': 'Caminho relativo ou nome da nota no vault do Obsidian (ex: "Projects/App.md").',
                    },
                    'heading': {
                        'type': 'string',
                        'description': 'Título de seção/heading opcional para ler apenas essa parte da nota.',
                    },
                    'max_chars': {
                        'type': 'integer',
                        'description': 'Limite máximo de caracteres a retornar (padrão 5000, máximo 12000).',
                        'minimum': 200,
                        'maximum': 12000,
                    },
                },
                'required': ['path'],
            },
        })
        specs.append({
            'name': 'get_obsidian_note_links',
            'description': (
                'Explora as conexões de uma nota no Obsidian sob demanda — links de saída (outgoing_links), '
                'notas que apontam para ela (backlinks) e opcionalmente conexões de 2º grau (include_2hop), '
                'sem carregar o texto das notas.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {
                        'type': 'string',
                        'description': 'Caminho relativo ou título da nota no vault do Obsidian (ex: "Projects/App.md").',
                    },
                    'direction': {
                        'type': 'string',
                        'enum': ['both', 'outgoing', 'backlinks'],
                        'description': 'Direção das conexões a retornar (padrão "both").',
                    },
                    'include_2hop': {
                        'type': 'boolean',
                        'description': 'Se true, inclui também conexões de 2º grau (vizinhos dos vizinhos). Padrão false.',
                    },
                    'limit': {
                        'type': 'integer',
                        'description': 'Quantidade máxima de links por direção (padrão 25, mínimo 1, máximo 50).',
                        'minimum': 1,
                        'maximum': 50,
                    },
                },
                'required': ['path'],
            },
        })
    if include_image_gen:
        specs.append({
            'name': 'generate_image',
            'description': (
                'Gera uma imagem a partir de uma descrição detalhada quando o usuário pedir para criar, '
                'desenhar ou gerar uma imagem, ilustração, capa ou visual.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'prompt': {
                        'type': 'string',
                        'description': 'Prompt detalhado e claro descrevendo a imagem a ser gerada.',
                    },
                    'aspect_ratio': {
                        'type': 'string',
                        'enum': ['1:1', '16:9', '9:16', '4:3', '3:4'],
                        'description': 'Proporção da imagem (padrão "1:1").',
                    },
                    'provider': {
                        'type': 'string',
                        'enum': ['openai', 'gemini'],
                        'description': (
                            'Provedor opcional. Informe apenas se o usuário pedir explicitamente OpenAI ou Gemini; '
                            'caso contrário omita para usar o padrão configurado.'
                        ),
                    },
                },
                'required': ['prompt'],
            },
        })
    return specs


def _to_openai_tools(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{'type': 'function', 'function': spec} for spec in specs]


def _sanitize_gemini_schema(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            key: _sanitize_gemini_schema(value)
            for key, value in node.items()
            if key not in ('minimum', 'maximum', 'additionalProperties')
        }
    if isinstance(node, list):
        return [_sanitize_gemini_schema(item) for item in node]
    return node


def _to_gemini_tools(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not specs:
        return []
    declarations = [
        {
            'name': spec['name'],
            'description': spec['description'],
            'parameters': _sanitize_gemini_schema(spec['parameters']),
        }
        for spec in specs
    ]
    return [{'functionDeclarations': declarations}]


def _coerce_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    if value is None or value == '':
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _coerce_bool(value: Any, *, default: bool = False) -> bool:
    if value is None or value == '':
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ('true', '1', 'yes', 'sim'):
            return True
        if lowered in ('false', '0', 'no', 'nao', 'não'):
            return False
    return default


def _serialize_outgoing_link(link: Any) -> dict[str, Any]:
    item: dict[str, Any] = {}
    if getattr(link, 'path', None):
        item['path'] = link.path
    if getattr(link, 'title', ''):
        item['title'] = link.title
    if getattr(link, 'target_raw', ''):
        item['target_raw'] = link.target_raw
    if getattr(link, 'heading', ''):
        item['heading'] = link.heading
    if getattr(link, 'modified_at', ''):
        item['modified_at'] = link.modified_at
    return item


def _serialize_backlink(link: Any) -> dict[str, Any]:
    item: dict[str, Any] = {}
    if getattr(link, 'path', None):
        item['path'] = link.path
    if getattr(link, 'title', ''):
        item['title'] = link.title
    if getattr(link, 'modified_at', ''):
        item['modified_at'] = link.modified_at
    return item


class _QuickChatToolExecutor:
    def __init__(
        self,
        *,
        settings: AppSettings,
        secrets: SecretStore | None,
        on_status: Callable[[str], None] | None,
        rag_index: ObsidianVaultRAG | None,
        include_obsidian: bool,
        include_image_gen: bool,
        secret_values: tuple[str, ...] = (),
    ) -> None:
        self.settings = settings
        self.secrets = secrets
        self.on_status = on_status
        self.rag_index = rag_index
        self.include_obsidian = include_obsidian
        self.include_image_gen = include_image_gen
        self.secret_values = secret_values

        self.citations: list[QuickChatCitation] = []
        self.images: list[QuickChatImage] = []
        self.tool_events: list[str] = []
        self._citation_index_by_path: dict[str, int] = {}

    def _safe_status(self, text: str) -> None:
        _emit_status(self.on_status, text)

    def _record_citation(
        self,
        path: str,
        title: str,
        heading: str = '',
        obsidian_uri: str = '',
        created_at: str = '',
        modified_at: str = '',
    ) -> None:
        key = path.replace('\\', '/').strip().casefold()
        if not key:
            return
        existing_idx = self._citation_index_by_path.get(key)
        if existing_idx is None:
            self._citation_index_by_path[key] = len(self.citations)
            self.citations.append(
                QuickChatCitation(
                    path=path,
                    title=title,
                    heading=heading,
                    obsidian_uri=obsidian_uri,
                    created_at=created_at,
                    modified_at=modified_at,
                )
            )
            return
        existing = self.citations[existing_idx]
        if not existing.heading and heading:
            existing.heading = heading
        if not existing.obsidian_uri and obsidian_uri:
            existing.obsidian_uri = obsidian_uri
        if not existing.created_at and created_at:
            existing.created_at = created_at
        if not existing.modified_at and modified_at:
            existing.modified_at = modified_at

    def _get_rag_index(self) -> ObsidianVaultRAG:
        if self.rag_index is not None:
            return self.rag_index
        return _get_obsidian_rag_index(self.settings, self.secrets)

    def execute(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if tool_name == 'search_obsidian_notes':
                if not self.include_obsidian:
                    return {'error': 'Busca no Obsidian não está habilitada.'}
                return self._exec_search_obsidian_notes(args)
            if tool_name == 'read_obsidian_note':
                if not self.include_obsidian:
                    return {'error': 'Leitura de notas do Obsidian não está habilitada.'}
                return self._exec_read_obsidian_note(args)
            if tool_name == 'get_obsidian_note_links':
                if not self.include_obsidian:
                    return {'error': 'Exploração de links do Obsidian não está habilitada.'}
                return self._exec_get_obsidian_note_links(args)
            if tool_name == 'generate_image':
                if not self.include_image_gen:
                    return {'error': 'Geração de imagens não está habilitada.'}
                return self._exec_generate_image(args)
            return {'error': f'Ferramenta desconhecida: {tool_name}'}
        except Exception as exc:
            detail = _redact_secrets(str(exc) or type(exc).__name__, self.secret_values)
            return {'error': detail}

    def _exec_search_obsidian_notes(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get('query') or '').strip()
        folder = str(args.get('folder') or '').strip() or None
        tag = str(args.get('tag') or '').strip() or None
        modified_after = str(args.get('modified_after') or '').strip() or None
        modified_before = str(args.get('modified_before') or '').strip() or None
        created_after = str(args.get('created_after') or '').strip() or None
        created_before = str(args.get('created_before') or '').strip() or None
        sort_by = str(args.get('sort_by') or 'relevance').strip().lower() or 'relevance'
        if sort_by not in ('relevance', 'recent'):
            sort_by = 'relevance'
        limit = _coerce_int(args.get('limit'), default=5, minimum=1, maximum=10)

        has_filters = any((folder, tag, modified_after, modified_before, created_after, created_before))
        if not query and not has_filters and sort_by != 'recent':
            return {
                'error': (
                    'Informe o parâmetro "query", algum filtro (pasta, tag ou data) '
                    'ou use sort_by="recent" para listar notas recentes.'
                )
            }

        self._safe_status('Buscando no Obsidian…')
        event_label = query or f'sort_by={sort_by}'
        self.tool_events.append(f'search_obsidian_notes: {event_label}')

        index = self._get_rag_index()
        result = index.search(
            query=query,
            limit=limit,
            folder=folder,
            tag=tag,
            modified_after=modified_after,
            modified_before=modified_before,
            created_after=created_after,
            created_before=created_before,
            sort_by=sort_by,
            on_status=self._safe_status if self.on_status is not None else None,
        )

        hits_payload: list[dict[str, Any]] = []
        for hit in result.hits:
            self._record_citation(
                path=hit.path,
                title=hit.title,
                heading=hit.heading,
                obsidian_uri=hit.obsidian_uri,
                created_at=hit.created_at,
                modified_at=hit.modified_at,
            )
            hits_payload.append({
                'path': hit.path,
                'title': hit.title,
                'heading': hit.heading,
                'tags': list(hit.tags),
                'created_at': hit.created_at,
                'modified_at': hit.modified_at,
                'links_out_count': int(hit.links_out_count),
                'backlinks_count': int(hit.backlinks_count),
                'linked_notes': list(hit.linked_notes),
                'snippet': hit.snippet,
                'match_type': hit.match_type,
            })

        payload: dict[str, Any] = {
            'mode': result.mode,
            'total_notes': result.total_notes,
            'hits': hits_payload,
        }
        if result.warning:
            payload['warning'] = result.warning
        return payload

    def _exec_read_obsidian_note(self, args: dict[str, Any]) -> dict[str, Any]:
        path = str(args.get('path') or '').strip()
        if not path:
            return {'error': 'Informe o parâmetro "path" da nota.'}
        heading = str(args.get('heading') or '').strip() or None
        max_chars = _coerce_int(args.get('max_chars'), default=5000, minimum=200, maximum=12000)

        note_name = Path(path.replace('\\', '/')).stem or path
        self._safe_status(f'Lendo nota: {note_name}…')
        self.tool_events.append(f'read_obsidian_note: {path}')

        index = self._get_rag_index()
        note = index.read_note(path=path, heading=heading, max_chars=max_chars)
        self._record_citation(
            path=note.path,
            title=note.title,
            heading=heading or '',
            obsidian_uri=note.obsidian_uri,
            created_at=note.created_at,
            modified_at=note.modified_at,
        )
        return {
            'path': note.path,
            'title': note.title,
            'created_at': note.created_at,
            'modified_at': note.modified_at,
            'tags': list(note.tags),
            'headings': list(note.headings),
            'outgoing_links': [_serialize_outgoing_link(link) for link in note.outgoing_links[:25]],
            'backlinks': [_serialize_backlink(link) for link in note.backlinks[:25]],
            'content': note.content,
            'truncated': bool(note.truncated),
            'total_chars': int(note.total_chars),
        }

    def _exec_get_obsidian_note_links(self, args: dict[str, Any]) -> dict[str, Any]:
        path = str(args.get('path') or '').strip()
        if not path:
            return {'error': 'Informe o parâmetro "path" da nota.'}
        direction = str(args.get('direction') or 'both').strip().lower() or 'both'
        include_2hop = _coerce_bool(args.get('include_2hop'), default=False)
        limit = _coerce_int(args.get('limit'), default=25, minimum=1, maximum=50)

        note_name = Path(path.replace('\\', '/')).stem or path
        self._safe_status(f'Mapeando links: {note_name}…')
        self.tool_events.append(f'get_obsidian_note_links: {path}')

        index = self._get_rag_index()
        links_res = index.get_note_links(
            path=path,
            direction=direction,
            include_2hop=include_2hop,
            limit=limit,
        )
        self._record_citation(
            path=links_res.path,
            title=links_res.title,
            obsidian_uri=links_res.obsidian_uri,
            created_at=links_res.created_at,
            modified_at=links_res.modified_at,
        )
        payload: dict[str, Any] = {
            'path': links_res.path,
            'title': links_res.title,
            'created_at': links_res.created_at,
            'modified_at': links_res.modified_at,
            'outgoing_links': [_serialize_outgoing_link(link) for link in links_res.outgoing_links],
            'backlinks': [_serialize_backlink(link) for link in links_res.backlinks],
        }
        if include_2hop:
            payload['second_hop'] = [_serialize_backlink(link) for link in links_res.second_hop]
        return payload

    def _exec_generate_image(self, args: dict[str, Any]) -> dict[str, Any]:
        prompt = str(args.get('prompt') or '').strip()
        if not prompt:
            return {'error': 'Informe o parâmetro "prompt" para gerar a imagem.'}
        aspect_ratio = str(args.get('aspect_ratio') or '1:1').strip() or '1:1'
        requested_provider = str(args.get('provider') or '').strip().lower() or None
        provider = requested_provider or self.settings.desktop.quick_chat_image_provider

        self._safe_status('Gerando imagem…')
        self.tool_events.append(f'generate_image: {provider}')

        generated = image_gen.generate_image(
            prompt,
            settings=self.settings,
            provider=provider,
            aspect_ratio=aspect_ratio,
            allow_fallback=self.settings.desktop.quick_chat_image_fallback,
            secrets=self.secrets,
        )
        self.images.append(
            QuickChatImage(
                path=str(generated.path),
                provider=generated.provider,
                model=generated.model,
                prompt=generated.prompt,
                revised_prompt=generated.revised_prompt,
                width=generated.width,
                height=generated.height,
                fallback_used=bool(generated.fallback_used),
            )
        )
        return {
            'ok': True,
            'provider': generated.provider,
            'model': generated.model,
            'width': generated.width,
            'height': generated.height,
            'filename': Path(generated.path).name,
            'fallback_used': bool(generated.fallback_used),
        }


def _extract_response_error_text(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            err = payload.get('error')
            if isinstance(err, dict):
                return str(err.get('message') or err)
            if isinstance(err, str):
                return err
    except Exception:
        pass
    return (response.text or '')[:500]


def _is_unsupported_tools_error(response: httpx.Response) -> bool:
    if response.status_code != 400:
        return False
    text = _extract_response_error_text(response).lower()
    if 'tool' not in text and 'function' not in text:
        return False
    indicators = (
        'does not support',
        'not support',
        'not supported',
        'unsupported',
        'unknown field',
        'unrecognized',
        'invalid field',
        'cannot use tools',
    )
    return any(token in text for token in indicators)


def _extract_openai_message_text(content: Any) -> str:
    if content is None:
        return ''
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        chunks = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get('text'), str):
                chunks.append(part['text'])
            elif isinstance(part, str):
                chunks.append(part)
        return ''.join(chunks).strip()
    return str(content).strip()


def _parse_tool_arguments(raw_args: Any) -> tuple[dict[str, Any] | None, str | None]:
    if raw_args is None or raw_args == '':
        return {}, None
    if isinstance(raw_args, dict):
        return raw_args, None
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except json.JSONDecodeError as exc:
            return None, f'Argumentos JSON inválidos: {exc.msg}'
        if isinstance(parsed, dict):
            return parsed, None
        return None, 'Os argumentos da ferramenta devem ser um objeto JSON.'
    return None, 'Formato de argumentos inválido para a ferramenta.'


def _post_openai_chat(
    client: httpx.Client,
    provider: str,
    model: str,
    api_key: str,
    conversation: list[dict[str, Any]],
    openai_tools: list[dict[str, Any]] | None,
) -> httpx.Response:
    base_url = PROVIDER_BASE_URLS[provider].rstrip('/')
    body: dict[str, Any] = {
        'model': model,
        'messages': conversation,
    }
    if provider == 'openai':
        body['store'] = False
        if model.startswith(('gpt-5', 'gpt-6')):
            body['reasoning_effort'] = 'none'
    if openai_tools:
        body['tools'] = openai_tools
        body['tool_choice'] = 'auto'
    headers = {'Authorization': 'Bearer ' + api_key} if api_key else {}
    return client.post(base_url + '/chat/completions', headers=headers, json=body)


def _check_openai_status(response: httpx.Response) -> None:
    if response.status_code in (401, 403):
        raise QuickChatError('Confira a chave de API configurada em Settings & Keys.')
    if response.status_code == 429:
        raise QuickChatError('Limite da API atingido. Confira a cota ou tente novamente em instantes.')
    response.raise_for_status()


def _format_openai_message(msg: dict[str, Any]) -> dict[str, Any]:
    images = msg.get('images')
    if not images:
        return {'role': msg['role'], 'content': msg['content']}
    parts: list[dict[str, Any]] = []
    if msg.get('content'):
        parts.append({'type': 'text', 'text': msg['content']})
    for img in images:
        parts.append({
            'type': 'image_url',
            'image_url': {'url': f"data:{img['mime_type']};base64,{img['data_b64']}"},
        })
    return {'role': msg['role'], 'content': parts}


def _ask_openai_compatible(
    client: httpx.Client,
    provider: str,
    model: str,
    api_key: str,
    messages: list[dict[str, Any]],
    *,
    system_prompt: str = _SYSTEM_PROMPT,
    tool_specs: list[dict[str, Any]] | None = None,
    executor: _QuickChatToolExecutor | None = None,
) -> str:
    conversation: list[dict[str, Any]] = [
        {'role': 'system', 'content': system_prompt},
        *(_format_openai_message(m) for m in messages),
    ]
    openai_tools = _to_openai_tools(tool_specs) if (tool_specs and executor is not None) else None
    tools_active = bool(openai_tools)

    for round_idx in range(MAX_TOOL_ROUNDS):
        response = _post_openai_chat(
            client,
            provider,
            model,
            api_key,
            conversation,
            openai_tools if tools_active else None,
        )
        if tools_active and _is_unsupported_tools_error(response):
            tools_active = False
            response = _post_openai_chat(client, provider, model, api_key, conversation, None)

        _check_openai_status(response)
        message = response.json()['choices'][0]['message']
        tool_calls = message.get('tool_calls')

        if tools_active and executor is not None and isinstance(tool_calls, list) and tool_calls:
            conversation.append({
                'role': 'assistant',
                'content': message.get('content') or '',
                'tool_calls': tool_calls,
            })
            for call_idx, call in enumerate(tool_calls):
                if not isinstance(call, dict):
                    continue
                call_id = str(call.get('id') or f'call_{round_idx}_{call_idx}')
                fn_obj = call.get('function') if isinstance(call.get('function'), dict) else {}
                tool_name = str(fn_obj.get('name') or '').strip()
                parsed_args, parse_error = _parse_tool_arguments(fn_obj.get('arguments'))
                if parse_error is not None:
                    tool_result: dict[str, Any] = {'error': parse_error}
                else:
                    tool_result = executor.execute(tool_name, parsed_args or {})
                conversation.append({
                    'role': 'tool',
                    'tool_call_id': call_id,
                    'content': json.dumps(tool_result, ensure_ascii=False),
                })
            continue

        return _extract_openai_message_text(message.get('content'))

    # Reached MAX_TOOL_ROUNDS: request a final synthesis without tools.
    conversation.append({'role': 'user', 'content': _FINAL_SYNTHESIS_PROMPT})
    final_response = _post_openai_chat(client, provider, model, api_key, conversation, None)
    _check_openai_status(final_response)
    final_message = final_response.json()['choices'][0]['message']
    return _extract_openai_message_text(final_message.get('content'))


def _post_gemini_chat(
    client: httpx.Client,
    model: str,
    api_key: str,
    system_prompt: str,
    contents: list[dict[str, Any]],
    gemini_tools: list[dict[str, Any]] | None,
) -> httpx.Response:
    base_url = PROVIDER_BASE_URLS['gemini'].rstrip('/')
    body: dict[str, Any] = {
        'systemInstruction': {'parts': [{'text': system_prompt}]},
        'contents': contents,
    }
    if gemini_tools:
        body['tools'] = gemini_tools
    return client.post(
        f'{base_url}/models/{model}:generateContent',
        headers={'x-goog-api-key': api_key},
        json=body,
    )


def _check_gemini_status(response: httpx.Response) -> None:
    if response.status_code in (401, 403):
        raise QuickChatError('Confira a chave do Gemini configurada em Settings & Keys.')
    if response.status_code == 429:
        raise QuickChatError('Limite da API do Gemini atingido. Tente novamente em instantes.')
    response.raise_for_status()


def _format_gemini_message(msg: dict[str, Any]) -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    if msg.get('content'):
        parts.append({'text': msg['content']})
    for img in msg.get('images') or []:
        parts.append({
            'inlineData': {
                'mimeType': img['mime_type'],
                'data': img['data_b64'],
            }
        })
    return {
        'role': 'model' if msg['role'] == 'assistant' else 'user',
        'parts': parts,
    }


def _ask_gemini(
    client: httpx.Client,
    model: str,
    api_key: str,
    messages: list[dict[str, Any]],
    *,
    system_prompt: str = _SYSTEM_PROMPT,
    tool_specs: list[dict[str, Any]] | None = None,
    executor: _QuickChatToolExecutor | None = None,
) -> str:
    contents: list[dict[str, Any]] = [_format_gemini_message(m) for m in messages]
    gemini_tools = _to_gemini_tools(tool_specs) if (tool_specs and executor is not None) else None
    tools_active = bool(gemini_tools)

    for _round_idx in range(MAX_TOOL_ROUNDS):
        response = _post_gemini_chat(
            client,
            model,
            api_key,
            system_prompt,
            contents,
            gemini_tools if tools_active else None,
        )
        if tools_active and _is_unsupported_tools_error(response):
            tools_active = False
            response = _post_gemini_chat(client, model, api_key, system_prompt, contents, None)

        _check_gemini_status(response)
        candidate_content = response.json()['candidates'][0]['content']
        parts = candidate_content.get('parts') or []
        fn_calls = [
            part['functionCall']
            for part in parts
            if isinstance(part, dict) and isinstance(part.get('functionCall'), dict)
        ]

        if tools_active and executor is not None and fn_calls:
            contents.append({
                'role': candidate_content.get('role') or 'model',
                'parts': parts,
            })
            response_parts: list[dict[str, Any]] = []
            for fn_call in fn_calls:
                tool_name = str(fn_call.get('name') or '').strip()
                raw_args = fn_call.get('args')
                args = raw_args if isinstance(raw_args, dict) else {}
                tool_result = executor.execute(tool_name, args)
                response_parts.append({
                    'functionResponse': {
                        'name': tool_name,
                        'response': tool_result,
                    }
                })
            contents.append({
                'role': 'user',
                'parts': response_parts,
            })
            continue

        return ''.join(part.get('text', '') for part in parts if isinstance(part, dict)).strip()

    # Reached MAX_TOOL_ROUNDS: request a final synthesis without tools.
    contents.append({'role': 'user', 'parts': [{'text': _FINAL_SYNTHESIS_PROMPT}]})
    final_response = _post_gemini_chat(client, model, api_key, system_prompt, contents, None)
    _check_gemini_status(final_response)
    final_parts = final_response.json()['candidates'][0]['content'].get('parts') or []
    return ''.join(part.get('text', '') for part in final_parts if isinstance(part, dict)).strip()


def _ask_codex(messages: list[dict[str, Any]], timeout: float = 45.0) -> str:
    if any(m.get('images') for m in messages):
        raise QuickChatError(
            'Enviar imagens coladas requer uma chave da OpenAI ou Gemini configurada em Settings & Keys.'
        )
    transcript = [_SYSTEM_PROMPT, '', 'Histórico da conversa:']
    for item in messages:
        speaker = 'Usuário' if item['role'] == 'user' else 'Assistente'
        transcript.append(f'{speaker}: {item["content"]}')
    transcript.append('Assistente:')
    prompt = '\n'.join(transcript)
    with tempfile.TemporaryDirectory(prefix='brain-quick-chat-') as directory:
        result = _codex(
            'exec', '-m', 'gpt-6-luna', '-c', 'project_doc_max_bytes=0',
            '--enable', 'skip_host_skill_discovery', '--ephemeral', '--ignore-user-config',
            '--skip-git-repo-check', '--sandbox', 'read-only', '--disable', 'shell_tool',
            '--disable', 'unified_exec', '--disable', 'apps', '--disable', 'plugins',
            '--disable', 'hooks', '--disable', 'memories', '--disable', 'multi_agent',
            '-c', 'web_search="disabled"', '-c', 'forced_login_method="chatgpt"',
            '-c', 'model_reasoning_effort="low"', '-', cwd=directory,
            input=prompt.encode('utf-8'), timeout=timeout,
        )
    if result.returncode:
        raise QuickChatError('O ChatGPT (Codex) não conseguiu responder. Confira o login e a conexão.')
    return result.stdout.decode('utf-8', errors='replace').strip()


def ask_quick_chat_rich(
    messages: list[dict[str, str]],
    settings: AppSettings | None = None,
    secrets: SecretStore | None = None,
    *,
    client: httpx.Client | None = None,
    timeout: float = 30.0,
    on_status: Callable[[str], None] | None = None,
    enable_tools: bool = True,
    rag_index: ObsidianVaultRAG | None = None,
) -> QuickChatResponse:
    """Send multi-turn messages with optional on-demand Obsidian RAG & image generation tools."""
    clean_messages = _normalize_messages(messages)
    cfg = settings if settings is not None else AppSettings.load()
    sec = secrets if secrets is not None else SecretStore()
    resolved = resolve_quick_chat_provider(cfg, sec)
    if resolved is None:
        raise QuickChatError(
            'Configure uma chave de IA em Settings & Keys ou faça login no ChatGPT para usar o chat rápido.'
        )
    provider, model, api_key = resolved

    tools_supported = enable_tools and provider != 'chatgpt'
    include_obsidian = tools_supported and _obsidian_tools_available(cfg, rag_index)
    include_image_gen = tools_supported
    tool_specs = _build_tool_specs(
        include_obsidian=include_obsidian,
        include_image_gen=include_image_gen,
    )
    system_prompt = _build_system_prompt(
        include_obsidian=include_obsidian,
        include_image_gen=include_image_gen,
    )
    secret_values = tuple(
        v
        for v in (
            api_key,
            _get_secret(sec, 'OPENAI_API_KEY'),
            _get_secret(sec, 'GEMINI_API_KEY'),
        )
        if v
    )
    executor = (
        _QuickChatToolExecutor(
            settings=cfg,
            secrets=sec,
            on_status=on_status,
            rag_index=rag_index,
            include_obsidian=include_obsidian,
            include_image_gen=include_image_gen,
            secret_values=secret_values,
        )
        if tool_specs
        else None
    )

    try:
        if provider == 'chatgpt':
            reply = _ask_codex(clean_messages, timeout=max(timeout, 45.0))
        elif client is not None:
            reply = (
                _ask_gemini(
                    client,
                    model,
                    api_key,
                    clean_messages,
                    system_prompt=system_prompt,
                    tool_specs=tool_specs,
                    executor=executor,
                )
                if provider == 'gemini'
                else _ask_openai_compatible(
                    client,
                    provider,
                    model,
                    api_key,
                    clean_messages,
                    system_prompt=system_prompt,
                    tool_specs=tool_specs,
                    executor=executor,
                )
            )
        else:
            with httpx.Client(timeout=timeout) as http_client:
                reply = (
                    _ask_gemini(
                        http_client,
                        model,
                        api_key,
                        clean_messages,
                        system_prompt=system_prompt,
                        tool_specs=tool_specs,
                        executor=executor,
                    )
                    if provider == 'gemini'
                    else _ask_openai_compatible(
                        http_client,
                        provider,
                        model,
                        api_key,
                        clean_messages,
                        system_prompt=system_prompt,
                        tool_specs=tool_specs,
                        executor=executor,
                    )
                )
    except QuickChatError:
        raise
    except (httpx.TimeoutException, subprocess.TimeoutExpired) as exc:
        raise QuickChatError('A IA demorou demais para responder. Tente novamente.') from exc
    except (httpx.HTTPError, TranslationError, ValueError, KeyError, IndexError, TypeError, OSError) as exc:
        raise QuickChatError('Não foi possível falar com a IA agora. Confira a conexão e as chaves configuradas.') from exc

    citations = executor.citations if executor is not None else []
    images = executor.images if executor is not None else []
    tool_events = executor.tool_events if executor is not None else []

    if not reply and images:
        reply = 'Imagem gerada.'
    if not reply:
        raise QuickChatError('A IA retornou uma resposta vazia. Tente reformular sua pergunta.')

    return QuickChatResponse(
        text=reply,
        citations=citations,
        images=images,
        tool_events=tool_events,
    )


def ask_quick_chat(
    messages: list[dict[str, str]],
    settings: AppSettings | None = None,
    secrets: SecretStore | None = None,
    *,
    client: httpx.Client | None = None,
    timeout: float = 30.0,
    on_status: Callable[[str], None] | None = None,
    enable_tools: bool = True,
    rag_index: ObsidianVaultRAG | None = None,
) -> str:
    """Send multi-turn messages to the configured or fallback AI provider and return plain reply text."""
    return ask_quick_chat_rich(
        messages,
        settings,
        secrets,
        client=client,
        timeout=timeout,
        on_status=on_status,
        enable_tools=enable_tools,
        rag_index=rag_index,
    ).text

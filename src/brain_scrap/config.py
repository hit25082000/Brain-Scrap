import json
import os
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, Field, model_validator
from .models import DuplicatePolicy

class ObsidianSettings(BaseModel):
    vault_path: str = Field(default_factory=lambda: str(data_dir() / "Notas"))
    target_folder: str = "Domain"
    auto_organize_categories: bool = True
    allow_new_categories: bool = True
    category_max_depth: int = Field(default=2, ge=1)
    default_category: str = "General"
    note_layout: Literal["flat", "folder"] = "flat"
    duplicate_policy: DuplicatePolicy = DuplicatePolicy.skip
    include_raw_collapsible: bool = True
    open_notification_link: bool = True

class ApifySettings(BaseModel):
    enabled: bool = False
    x_actor: str = "apidojo/tweet-scraper"
    use_for_youtube: bool = False
    youtube_actor: str = "streamers/youtube-scraper"
    use_for_instagram: bool = False
    instagram_actor: str = "apify/instagram-scraper"
    web_actor: str = "apify/website-content-crawler"
    timeout_seconds: int = 120
    fallback_without_apify: bool = True

class TranscriptionSettings(BaseModel):
    provider: str = ""
    model: str = ""
    mode: str = "captions_first"
    language: str = "auto"
    max_chunk_mb: int = 22

class ScrapingSettings(BaseModel):
    use_jina_reader: bool = False
    transcribe_instagram_reels: bool = True

class FormatterSettings(BaseModel):
    provider: str = ""
    model: str = ""
    decision_model: str = ""
    output_language: str = "pt-BR"
    include_wikilinks: bool = True
    max_input_chars: int = Field(default=120000, ge=1)

class ThoughtAnalysisSettings(BaseModel):
    model: Literal['', 'gpt-6-luna', 'gpt-6.1-terra'] = ''

    @model_validator(mode='before')
    @classmethod
    def migrate_legacy_local_model(cls, value):
        if isinstance(value, dict) and (value.get('ollama_url') or value.get('embedding_model')):
            return {'model': value.get('model') if value.get('model') in ('gpt-6-luna', 'gpt-6.1-terra') else 'gpt-6.1-terra'}
        return value

class DesktopSettings(BaseModel):
    menu_hotkey: str = 'F8'
    quick_chat_hotkey: str = 'F10'
    transcript_hotkey: str = ''
    translation_hotkey: str = 'F7'
    suggest_translation: bool = False
    translation_provider: Literal['openai', 'chatgpt'] = 'openai'
    quick_chat_obsidian_rag_enabled: bool = True
    quick_chat_image_provider: Literal['openai', 'gemini'] = 'openai'
    quick_chat_image_fallback: bool = True
    quick_chat_obsidian_image_folder: str = 'Assets'
    start_with_windows: bool = False
    show_notifications: bool = True
    show_cursor_feedback: bool = True
    api_port: int = 18765
    fallback_clipboard_capture: bool = True

def data_dir() -> Path:
    return Path(os.environ.get("BRAIN_SCRAP_COMMUNITY_DIR") or (Path(os.environ.get("APPDATA", Path.home())) / "Brain-Scrap Community"))

class AppSettings(BaseModel):
    hotkeys: list[str] = Field(default_factory=lambda: ["F9", "Ctrl+Alt+S"])
    active_storage: str = "obsidian"
    obsidian: ObsidianSettings = Field(default_factory=ObsidianSettings)
    apify: ApifySettings = Field(default_factory=ApifySettings)
    scraping: ScrapingSettings = Field(default_factory=ScrapingSettings)
    transcription: TranscriptionSettings = Field(default_factory=TranscriptionSettings)
    formatter: FormatterSettings = Field(default_factory=FormatterSettings)
    desktop: DesktopSettings = Field(default_factory=DesktopSettings)
    thought_analysis: ThoughtAnalysisSettings = Field(default_factory=ThoughtAnalysisSettings)

    @classmethod
    def load(cls, directory: Path | None = None):
        path = (directory or data_dir()) / "settings.json"
        if not path.exists():
            vault = path.parent / "Notas"
            vault.mkdir(parents=True, exist_ok=True)
            return cls(obsidian=ObsidianSettings(vault_path=str(vault.resolve())))
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            desktop = raw.get("desktop")
            if isinstance(desktop, dict) and "quick_chat_hotkey" not in desktop:
                if str(desktop.get("transcript_hotkey") or "").strip().upper() == "F10":
                    desktop["transcript_hotkey"] = ""
                    desktop["quick_chat_hotkey"] = "F10"
        return cls.model_validate(raw)

    def save(self, directory: Path | None = None):
        path = (directory or data_dir()) / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.model_dump_json(indent=2), encoding="utf-8")

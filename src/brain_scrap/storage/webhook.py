import hashlib
import json
from pathlib import Path
import httpx
from .base import BrainStorage
from .obsidian import _atomic_write, _vault_lock
from ..models import NoteDraft, StorageReceipt

class JsonFolderBrainStorage(BrainStorage):
    storage_id = 'json_folder'
    display_name = 'JSON folder'
    def __init__(self, directory): self.directory = Path(directory)
    def health_check(self): return {'ok': self.directory.is_dir()}
    def get_capabilities(self): return {'json': True, 'deep_link': False}
    def save_note(self, draft: NoteDraft, markdown: str, idempotency_key: str) -> StorageReceipt:
        if not idempotency_key: raise ValueError('Idempotency key required')
        self.directory.mkdir(parents=True, exist_ok=True)
        root = self.directory.resolve(strict=True)
        note_id = hashlib.sha256(idempotency_key.encode()).hexdigest()
        path = root / (note_id + '.json')
        with _vault_lock(root):
            if path.is_symlink(): raise ValueError('Invalid target path')
            action = 'skipped' if path.exists() else 'created'
            if action == 'created':
                _atomic_write(path, json.dumps({'draft': draft.model_dump(mode='json'), 'markdown': markdown}, ensure_ascii=False, indent=2))
        return StorageReceipt(storage_id=self.storage_id, note_id=note_id, path_or_uri=str(path), duplicate_action=action)

class WebhookBrainStorage(BrainStorage):
    storage_id = 'webhook'
    display_name = 'Webhook'
    def __init__(self, url, token=None, timeout=30):
        self.url, self.token, self.timeout = url, token, timeout
    def health_check(self): return {'ok': bool(self.url)}
    def get_capabilities(self): return {'webhook': True, 'deep_link': False}
    def save_note(self, draft: NoteDraft, markdown: str, idempotency_key: str) -> StorageReceipt:
        if not idempotency_key: raise ValueError('Idempotency key required')
        headers = {'Idempotency-Key': idempotency_key}
        if self.token: headers['Authorization'] = 'Bearer ' + self.token
        response = httpx.post(self.url, json={'draft': draft.model_dump(mode='json'), 'markdown': markdown, 'idempotencyKey': idempotency_key}, headers=headers, timeout=self.timeout)
        response.raise_for_status()
        return StorageReceipt(storage_id=self.storage_id, note_id=idempotency_key, path_or_uri=self.url, duplicate_action='submitted')

from abc import ABC, abstractmethod
from ..models import NoteDraft, StorageReceipt

class BrainStorage(ABC):
    storage_id: str
    display_name: str
    def list_existing_categories(self) -> list[str]: return []
    @abstractmethod
    def save_note(self, draft: NoteDraft, markdown: str, idempotency_key: str) -> StorageReceipt: ...
    @abstractmethod
    def health_check(self) -> dict: ...
    @abstractmethod
    def get_capabilities(self) -> dict: ...

class StorageRegistry:
    def __init__(self):
        self._adapters = {}
    def register(self, storage: BrainStorage):
        self._adapters[storage.storage_id] = storage
    def get(self, storage_id: str) -> BrainStorage:
        return self._adapters[storage_id]

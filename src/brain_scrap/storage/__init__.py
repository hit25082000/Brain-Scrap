from .base import BrainStorage, StorageRegistry
from .obsidian import ObsidianVaultStorage
from .webhook import JsonFolderBrainStorage, WebhookBrainStorage

def build_storage_registry(settings, *, json_folder=None, webhook_url=None, webhook_token=None):
    registry = StorageRegistry()
    registry.register(ObsidianVaultStorage(settings.obsidian))
    if json_folder is not None: registry.register(JsonFolderBrainStorage(json_folder))
    if webhook_url: registry.register(WebhookBrainStorage(webhook_url, webhook_token))
    return registry

__all__ = ['BrainStorage', 'StorageRegistry', 'ObsidianVaultStorage', 'JsonFolderBrainStorage', 'WebhookBrainStorage', 'build_storage_registry']

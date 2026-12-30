from brain_scrap.config import AppSettings
from brain_scrap.models import CaptureJob, JobStatus

def test_settings_roundtrip(tmp_path):
    settings = AppSettings()
    settings.save(tmp_path)
    assert AppSettings.load(tmp_path) == settings
    assert settings.obsidian.target_folder == "Domain"
    assert settings.obsidian.duplicate_policy.value == "skip"

def test_job_defaults():
    assert CaptureJob(url="https://example.com").status == JobStatus.queued

def test_job_recovery(tmp_path):
    from brain_scrap.db import JobStore
    store = JobStore(tmp_path)
    job = store.create_job(CaptureJob(url="https://example.com", status=JobStatus.scraping))
    assert store.recover_interrupted_jobs() == 1
    assert store.get_job(job.id).status == JobStatus.failed

def test_job_store_adds_identity_columns_to_legacy_database(tmp_path):
    import sqlite3
    from brain_scrap.db import JobStore
    job = CaptureJob(url="https://www.twitter.com/status/123?utm_source=x", status=JobStatus.completed)
    db = sqlite3.connect(tmp_path / "brain_scrap.db")
    db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, url TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL)")
    db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?)", (job.id, job.url, job.status.value, job.created_at.isoformat(), job.model_dump_json()))
    db.commit(); db.close()
    store = JobStore(tmp_path)
    columns = {row[1] for row in store._db.execute("PRAGMA table_info(jobs)")}
    assert {"canonical_url", "source_fingerprint"}.issubset(columns)
    found = store.find_completed_duplicate("https://x.com/status/123")
    assert found and found.id == job.id

def test_obsidian_write_and_collision(tmp_path):
    from brain_scrap.config import ObsidianSettings
    from brain_scrap.models import NoteDraft
    from brain_scrap.storage.obsidian import ObsidianVaultStorage
    adapter = ObsidianVaultStorage(ObsidianSettings(vault_path=str(tmp_path), auto_organize_categories=False, duplicate_policy="rename"))
    first = adapter.save_note(NoteDraft(title="A:B"), "hello", "1")
    second = adapter.save_note(NoteDraft(title="A:B"), "again", "2")
    assert (tmp_path / "Domain" / "A_B.md").read_text() == "hello"
    assert second.duplicate_action == "renamed"
    assert first.deep_link.startswith("obsidian://open?")

def test_obsidian_rejects_traversal(tmp_path):
    import pytest
    from brain_scrap.config import ObsidianSettings
    from brain_scrap.models import NoteDraft
    from brain_scrap.storage.obsidian import ObsidianVaultStorage
    adapter = ObsidianVaultStorage(ObsidianSettings(vault_path=str(tmp_path), target_folder="../escape"))
    with pytest.raises(ValueError):
        adapter.save_note(NoteDraft(title="test"), "x", "1")

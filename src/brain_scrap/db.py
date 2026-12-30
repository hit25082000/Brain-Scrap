import sqlite3
import threading
import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from .config import data_dir
from .models import CaptureJob, JobStatus
from .scrapers.base import canonicalize_url

_ACTIVE_STATUSES = (JobStatus.queued, JobStatus.capturing, JobStatus.scraping,
                    JobStatus.transcribing, JobStatus.formatting, JobStatus.saving)


def _identity(value: str) -> tuple[str | None, str]:
    text = str(value).strip()
    if text.lower().startswith(('http://', 'https://')):
        canonical = canonicalize_url(text)
        return canonical, 'url:' + canonical
    normalized = os.path.normcase(os.path.abspath(os.path.expanduser(text)))
    return None, 'file:' + normalized

def _is_thought_receipt(job):
    if job.storage_id != 'obsidian' or not job.saved_path:
        return False
    from .storage.obsidian import is_thought
    return is_thought(Path(job.saved_path))


class JobStore:
    def __init__(self, directory: Path | None = None):
        folder = directory or data_dir()
        folder.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.path = folder / "brain_scrap.db"
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, url TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL)")
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(jobs)")}
        if "category" not in columns:
            self._db.execute("ALTER TABLE jobs ADD COLUMN category TEXT NOT NULL DEFAULT ''")
        if "canonical_url" not in columns:
            self._db.execute("ALTER TABLE jobs ADD COLUMN canonical_url TEXT NOT NULL DEFAULT ''")
        if "source_fingerprint" not in columns:
            self._db.execute("ALTER TABLE jobs ADD COLUMN source_fingerprint TEXT NOT NULL DEFAULT ''")
        # Backfill identity columns for older rows without changing their payloads.
        for row_id, raw_url, payload in self._db.execute("SELECT id, url, payload FROM jobs WHERE source_fingerprint='' OR canonical_url='' ").fetchall():
            try:
                job = CaptureJob.model_validate_json(payload)
                canonical, identity = _identity(raw_url)
                if job.source_type == 'file' or not raw_url.lower().startswith(('http://', 'https://')):
                    identity = _identity(raw_url)[1]
                    canonical = ''
                self._db.execute("UPDATE jobs SET canonical_url=?, source_fingerprint=? WHERE id=?", (canonical or '', hashlib.sha256(identity.encode()).hexdigest(), row_id))
            except Exception:
                continue
        self._db.execute("CREATE TABLE IF NOT EXISTS thought_submissions (id TEXT PRIMARY KEY, vault TEXT NOT NULL, body TEXT NOT NULL, title TEXT NOT NULL, path TEXT, analysis_status TEXT NOT NULL DEFAULT 'pending')")
        self._db.execute("CREATE TABLE IF NOT EXISTS scrap_note_submissions (id TEXT PRIMARY KEY, job_id TEXT NOT NULL, vault TEXT NOT NULL, body TEXT NOT NULL, formatted TEXT, done INTEGER NOT NULL DEFAULT 0)")
        self._db.execute("CREATE TABLE IF NOT EXISTS thought_analysis (id TEXT PRIMARY KEY, vault TEXT NOT NULL, thought_path TEXT NOT NULL, job_id TEXT, status TEXT NOT NULL DEFAULT 'pending', error TEXT NOT NULL DEFAULT '')")
        self._db.commit()

    def recover_analysis(self, vault):
        with self._lock, self._db:
            self._db.execute("UPDATE thought_analysis SET status='pending' WHERE vault=? AND status='analyzing'", (vault,))

    def enqueue_analysis(self, sid, vault, path, job_id=None):
        with self._lock, self._db:
            self._db.execute('INSERT OR IGNORE INTO thought_analysis (id,vault,thought_path,job_id) VALUES (?,?,?,?)', (sid, vault, path, job_id))

    def analysis_sources(self, vault):
        with self._lock:
            quick = self._db.execute('SELECT id,path,NULL FROM thought_submissions WHERE vault=? AND path IS NOT NULL', (vault,)).fetchall()
            scrap = self._db.execute('SELECT id,NULL,job_id FROM scrap_note_submissions WHERE vault=? AND done=1', (vault,)).fetchall()
            return quick + scrap

    def pending_analysis(self, vault):
        with self._lock:
            return self._db.execute("SELECT id,vault,thought_path,job_id,status,error FROM thought_analysis WHERE vault=? AND status IN ('pending','error') ORDER BY rowid", (vault,)).fetchall()

    def set_analysis_status(self, sid, status, error=''):
        if status not in ('pending', 'analyzing', 'completed', 'error'):
            raise ValueError('Estado inválido')
        with self._lock, self._db:
            self._db.execute('UPDATE thought_analysis SET status=?, error=? WHERE id=?', (status, error, sid))
            self._db.execute('UPDATE thought_submissions SET analysis_status=? WHERE id=?', (status, sid))

    def get_analysis(self, sid):
        with self._lock:
            return self._db.execute('SELECT id,vault,thought_path,job_id,status,error FROM thought_analysis WHERE id=?', (sid,)).fetchone()

    def analysis_for_job(self, job_id):
        with self._lock:
            return self._db.execute('SELECT id,status,error FROM thought_analysis WHERE job_id=? ORDER BY rowid', (job_id,)).fetchall()

    def get_scrap_note(self, sid):
        with self._lock:
            return self._db.execute('SELECT job_id, vault, body, formatted, done FROM scrap_note_submissions WHERE id=?', (sid,)).fetchone()

    def pending_scrap_notes(self, job_id=None):
        with self._lock:
            if job_id is None:
                return self._db.execute('SELECT id, job_id, body, vault FROM scrap_note_submissions WHERE done=0 ORDER BY rowid').fetchall()
            return self._db.execute('SELECT id, job_id, body, vault FROM scrap_note_submissions WHERE done=0 AND job_id=? ORDER BY rowid', (job_id,)).fetchall()

    def reserve_scrap_note(self, sid, job_id, vault, body):
        with self._lock, self._db:
            if self._db.execute('SELECT 1 FROM thought_submissions WHERE id=?', (sid,)).fetchone():
                raise ValueError('Identificador já usado para outra anotação.')
            row = self._db.execute('SELECT job_id, vault, body, formatted, done FROM scrap_note_submissions WHERE id=?', (sid,)).fetchone()
            if row and tuple(row[:3]) != (job_id, vault, body):
                raise ValueError('Identificador já usado para outra anotação.')
            if not row:
                self._db.execute('INSERT INTO scrap_note_submissions (id, job_id, vault, body) VALUES (?, ?, ?, ?)', (sid, job_id, vault, body))
                return None, False
            return row[3], bool(row[4])

    def format_scrap_note(self, sid, formatted):
        with self._lock, self._db:
            self._db.execute('UPDATE scrap_note_submissions SET formatted=? WHERE id=? AND formatted IS NULL', (formatted, sid))
            return self._db.execute('SELECT formatted FROM scrap_note_submissions WHERE id=?', (sid,)).fetchone()[0]

    def finish_scrap_note(self, sid, job_id, formatted, thought_path=None):
        with self._lock, self._db:
            row = self._db.execute('SELECT done FROM scrap_note_submissions WHERE id=?', (sid,)).fetchone()
            job = self.get_job(job_id)
            if not row[0]:
                job.user_note = (job.user_note + '\n\n' if job.user_note else '') + formatted
                job.updated_at = datetime.now(timezone.utc)
                self._db.execute('UPDATE jobs SET payload=? WHERE id=?', (job.model_dump_json(), job_id))
                self._db.execute('UPDATE scrap_note_submissions SET done=1 WHERE id=?', (sid,))
            if thought_path:
                vault = self._db.execute('SELECT vault FROM scrap_note_submissions WHERE id=?', (sid,)).fetchone()[0]
                self._db.execute('INSERT OR IGNORE INTO thought_analysis (id,vault,thought_path,job_id) VALUES (?,?,?,?)', (sid, vault, thought_path, job_id))
            return job

    def reserve_thought(self, submission_id, vault, body, title):
        with self._lock, self._db:
            if self._db.execute('SELECT 1 FROM scrap_note_submissions WHERE id=?', (submission_id,)).fetchone():
                raise ValueError('Identificador já usado para outra anotação.')
            row = self._db.execute('SELECT vault, body, title, path, analysis_status FROM thought_submissions WHERE id=?', (submission_id,)).fetchone()
            if row:
                if tuple(row[:3]) != (vault, body, title):
                    raise ValueError('Identificador já usado para outro conteúdo ou cofre.')
                return row
            self._db.execute('INSERT INTO thought_submissions (id, vault, body, title) VALUES (?, ?, ?, ?)', (submission_id, vault, body, title))
            return (vault, body, title, None, 'pending')

    def finish_thought(self, submission_id, path):
        with self._lock, self._db:
            self._db.execute('UPDATE thought_submissions SET path=? WHERE id=?', (path, submission_id))
            row = self._db.execute('SELECT vault FROM thought_submissions WHERE id=?', (submission_id,)).fetchone()
            self._db.execute('INSERT OR IGNORE INTO thought_analysis (id,vault,thought_path) VALUES (?,?,?)', (submission_id, row[0], path))

    def get_thought(self, submission_id):
        with self._lock:
            return self._db.execute('SELECT vault, body, title, path, analysis_status FROM thought_submissions WHERE id=?', (submission_id,)).fetchone()

    def create_job(self, job: CaptureJob) -> CaptureJob:
        with self._lock, self._db:
            canonical, identity = _identity(job.url)
            fingerprint = hashlib.sha256(identity.encode()).hexdigest()
            job.canonical_url = canonical
            job.source_fingerprint = fingerprint
            self._db.execute("INSERT INTO jobs (id, url, status, created_at, payload, category, canonical_url, source_fingerprint) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (job.id, job.url, job.status.value, job.created_at.isoformat(), job.model_dump_json(), job.category, canonical or '', fingerprint))
        return job

    def update_job(self, job: CaptureJob) -> CaptureJob:
        job.updated_at = datetime.now(timezone.utc)
        with self._lock, self._db:
            canonical, identity = _identity(job.url)
            fingerprint = hashlib.sha256(identity.encode()).hexdigest()
            job.canonical_url = canonical
            job.source_fingerprint = fingerprint
            cursor = self._db.execute("UPDATE jobs SET url=?, status=?, payload=?, category=?, canonical_url=?, source_fingerprint=? WHERE id=?", (job.url, job.status.value, job.model_dump_json(), job.category, canonical or '', fingerprint, job.id))
            if not cursor.rowcount:
                raise KeyError(job.id)
        return job

    def get_job(self, job_id: str) -> CaptureJob | None:
        with self._lock:
            row = self._db.execute("SELECT payload FROM jobs WHERE id=?", (job_id,)).fetchone()
        return CaptureJob.model_validate_json(row[0]) if row else None

    def list_jobs(self, limit: int = 50, status: JobStatus | None = None) -> list[CaptureJob]:
        with self._lock:
            if status is None:
                rows = self._db.execute("SELECT payload FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = self._db.execute("SELECT payload FROM jobs WHERE status=? ORDER BY created_at DESC LIMIT ?", (JobStatus(status).value, limit)).fetchall()
        return [CaptureJob.model_validate_json(row[0]) for row in rows]

    def find_completed_by_url(self, url: str) -> CaptureJob | None:
        with self._lock:
            rows = self._db.execute("SELECT payload FROM jobs WHERE url=? AND status=? ORDER BY created_at DESC", (url, JobStatus.completed.value)).fetchall()
        for (payload,) in rows:
            job = CaptureJob.model_validate_json(payload)
            if not _is_thought_receipt(job):
                return job
        return None

    def _find_duplicate(self, value: str, statuses, page_mode=None) -> CaptureJob | None:
        canonical, identity = _identity(value)
        fingerprint = hashlib.sha256(identity.encode()).hexdigest()
        with self._lock:
            rows = self._db.execute("SELECT payload FROM jobs WHERE status IN (%s) ORDER BY created_at DESC" % ','.join('?' for _ in statuses), tuple(s.value for s in statuses)).fetchall()
        for (payload,) in rows:
            job = CaptureJob.model_validate_json(payload)
            if _is_thought_receipt(job):
                continue
            if job.page_mode != page_mode:
                continue
            if page_mode == 'x_archive':
                from .scrapers.x_archive import post_id
                if post_id(job.url) == post_id(value):
                    return job
                continue
            if page_mode:
                # Client-side page routes may differ only by their fragment.
                if job.url == value:
                    return job
                continue
            if job.source_fingerprint == fingerprint:
                return job
            # Legacy and raw URLs may lack the new identity values.
            try:
                existing_canonical, existing_identity = _identity(job.url)
            except Exception:
                continue
            if existing_identity == identity or (canonical and existing_canonical == canonical):
                return job
        return None

    def find_completed_duplicate(self, url_or_path: str) -> CaptureJob | None:
        return self._find_duplicate(url_or_path, (JobStatus.completed,))

    def find_active_duplicate(self, url_or_path: str, *, page_mode=None) -> CaptureJob | None:
        return self._find_duplicate(url_or_path, _ACTIVE_STATUSES, page_mode)

    def delete_job(self, job_id: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM jobs WHERE id=?", (job_id,))

    def sync_notes(self, updates):
        """Keep capture receipts, including pending ones, aligned with the vault."""
        with self._lock, self._db:
            rows = self._db.execute("SELECT payload FROM jobs").fetchall()
            for (payload,) in rows:
                job = CaptureJob.model_validate_json(payload)
                if not job.saved_path or job.page_mode or Path(job.saved_path) not in updates:
                    continue
                path, link, meta = updates[Path(job.saved_path)]
                job.saved_path, job.deep_link = str(path), link
                job.title, job.category = meta['title'], meta['category']
                job.confidence_label, job.signal_label = meta['confianca'], meta['sinal']
                self._db.execute('UPDATE jobs SET payload=?,category=? WHERE id=?',
                                 (job.model_dump_json(), job.category, job.id))

    def restore_note_receipts(self, history, updates):
        """Undo path metadata after a failed batch without replacing newer job data."""
        with self._lock, self._db:
            for previous in history:
                if not previous.saved_path or Path(previous.saved_path) not in updates:
                    continue
                current = self.get_job(previous.id)
                if not current or current.saved_path != str(updates[Path(previous.saved_path)][0]):
                    continue
                current.saved_path, current.deep_link = previous.saved_path, previous.deep_link
                current.title, current.category = previous.title, previous.category
                current.confidence_label, current.signal_label = previous.confidence_label, previous.signal_label
                self._db.execute('UPDATE jobs SET payload=?, category=? WHERE id=?',
                                 (current.model_dump_json(), current.category, current.id))

    def recover_interrupted_jobs(self) -> int:
        statuses = (JobStatus.queued, JobStatus.capturing, JobStatus.scraping, JobStatus.transcribing, JobStatus.formatting, JobStatus.saving)
        with self._lock:
            jobs = [job for status in statuses for job in self.list_jobs(limit=1000000, status=status)]
            for job in jobs:
                job.status = JobStatus.failed
                job.error = "Interrupted by application restart"
                self.update_job(job)
        return len(jobs)

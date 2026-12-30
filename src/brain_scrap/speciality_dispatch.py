"""Serialize automatic Codex work for the local Brain-Scrap installation."""
from contextlib import contextmanager
import sqlite3

from .storage.obsidian import _vault_lock


class DispatchError(RuntimeError):
    pass


class SubscriptionArbiter:
    def __init__(self, database):
        self.database = database
        self.lock = database.parent / 'subscription-dispatch'
        self.lock.mkdir(exist_ok=True)
        with self.connection() as db:
            db.execute('CREATE TABLE IF NOT EXISTS speciality_attempts (vault TEXT, week TEXT, '
                       'id TEXT, state TEXT, PRIMARY KEY(vault,week,id))')

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.database, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _demand(db):
        return db.execute("SELECT 1 FROM thought_analysis WHERE status IN ('pending','analyzing') LIMIT 1").fetchone() is not None

    def thought_pending(self):
        with self.connection() as db:
            return self._demand(db)

    def thought(self):
        return _vault_lock(self.lock)

    @contextmanager
    def publication(self):
        """Linearize a local publication with durable thought-queue writes."""
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if self._demand(db):
                raise DispatchError('Resultado descartado porque um pensamento tem prioridade.')
            yield db

    def speciality(self, vault, week, identity, run):
        if self.thought_pending():
            raise DispatchError('Pensamentos têm prioridade. Tente depois de concluir a análise pendente.')
        with _vault_lock(self.lock):
            with self.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                if self._demand(db):
                    raise DispatchError('Pensamentos têm prioridade.')
                hit = db.execute('SELECT state FROM speciality_attempts WHERE vault=? AND week=? AND id=?',
                                 (vault, week, identity)).fetchone()
                if hit:
                    raise DispatchError('Este envio já foi reservado. Revise e autorize um novo lote.')
                count = db.execute('SELECT count(*) FROM speciality_attempts WHERE vault=? AND week=?',
                                   (vault, week)).fetchone()[0]
                if count >= 5:
                    raise DispatchError('Cinco tentativas já reservadas no ciclo.')
                db.execute('INSERT INTO speciality_attempts VALUES (?,?,?,?)', (vault, week, identity, 'reserved'))
            state = 'uncertain'
            try:
                if self.thought_pending():
                    raise DispatchError('Envio cancelado porque um pensamento tem prioridade.')
                result = run(self.thought_pending)
                if self.thought_pending():
                    raise DispatchError('Resultado descartado porque um pensamento tem prioridade.')
                state = 'complete'
                return result
            finally:
                with self.connection() as db:
                    db.execute('UPDATE speciality_attempts SET state=? WHERE vault=? AND week=? AND id=?',
                               (state, vault, week, identity))

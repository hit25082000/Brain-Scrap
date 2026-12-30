"""Measure candidate quality and incremental coverage on fictional notes."""
import json
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
from time import perf_counter
import tracemalloc
from types import SimpleNamespace
from uuid import uuid4

from speciality_preview import seed_library

from brain_scrap.db import JobStore
from brain_scrap.speciality import SpecialityService
from brain_scrap.speciality_encoder import local_encoder
from brain_scrap.speciality_reference import read_latest


EXPECTED = {
    'Critérios de aceite': {
        'Reunião de escopo.md', 'Entrega de reservas.md', 'Erros de agenda.md', 'Conferência de pedidos.md',
    },
    'Acessibilidade de teclado': {
        'Travessia.md', 'Teclas no seletor.md', 'Diálogo de confirmação.md', 'Barra lateral.md',
    },
}


def main():
    if local_encoder() is None:
        raise SystemExit('Configure BRAIN_SCRAP_COMMUNITY_ENCODER_DIR para o ensaio semântico.')
    with tempfile.TemporaryDirectory(prefix='library-corpus-') as directory, ExitStack() as connections:
        root = Path(directory).resolve()
        vault = root / 'vault'
        vault.mkdir()
        (vault / '.brain-scrap-fixture').touch()
        includes = seed_library(vault, 1001)
        os.environ['BRAIN_SCRAP_SPECIALITY_TEST_ROOT'] = str(root)
        os.environ['BRAIN_SCRAP_COMMUNITY_DIR'] = str(root / 'data')
        settings = SimpleNamespace(obsidian=SimpleNamespace(vault_path=str(vault)))
        store = SimpleNamespace(load=lambda: settings)
        jobs = JobStore(root / 'data')
        connections.callback(jobs._db.close)
        service = SpecialityService(store, jobs)
        _, key = service.vault()
        config = service.save_config(key, {**service.config(key), 'includes': includes})
        service.request_run(uuid4().hex, 'discover')
        tracemalloc.start()
        started = perf_counter()
        counted = []
        for index in range(12):
            cycle = service.tick()
            counted.append(cycle['processed'])
            if index == 4:
                connections.close()
                jobs = JobStore(root / 'data')
                connections.callback(jobs._db.close)
                service = SpecialityService(store, jobs)
            if cycle['state'] == 'ready':
                break
        seconds = perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert cycle['state'] == 'ready' and cycle['remaining'] == 0
        assert counted == [*range(100, 1001, 100), 1001]
        proposals = [item for item in service.review_proposals(key, config) if item['kind'] == 'topic']
        assert len(proposals) == len(EXPECTED), [(item['name'], item['pinned']) for item in proposals]
        positive = emitted = grounded = published_count = 0
        matched = {}
        for item in proposals:
            details = service.library_detail(item['id'])
            paths = {Path(source['path']).name for source in details['items']}
            if 'Cópia.md' in paths:
                paths = (paths - {'Cópia.md'}) | {'Reunião de escopo.md'}
            name, = [name for name, expected in EXPECTED.items() if paths == expected]
            matched[name] = item['id']
            assert details['source_total'] == 4 and len(item['headings']) == 2
            positive += len(paths & EXPECTED[name])
            emitted += len(paths)
        assert len(matched) == len(EXPECTED)
        details = service.library_detail(matched['Critérios de aceite'])
        assert any(edge['id'] == matched['Acessibilidade de teclado'] for edge in details['connections'])
        for item in proposals:
            details = service.library_detail(item['id'])
            service.decide_proposal(item['id'], 'accept', fingerprint=details['fingerprint'])
            revision = read_latest(vault, item['id'])['revision']
            for source in revision['content']['items']:
                published_count += 1
                line = (vault / source['path']).read_text(encoding='utf-8').splitlines()[source['line'] - 1]
                assert source['quote'] in line and service.source_current(vault, source)
                grounded += 1
        print(json.dumps({'mode': 'local_encoder', 'eligible': 1001, 'processed': cycle['processed'], 'batches': len(counted),
                          'restarted_after': counted[4], 'seconds_traced': round(seconds, 2),
                          'peak_python_mib': round(peak / (1024 * 1024), 2),
                          'correct_links': positive, 'emitted_links': emitted, 'expected_links': 8,
                          'grounded_citations': grounded, 'published_citations': published_count,
                          'signature_attempts': 0}, ensure_ascii=False))


if __name__ == '__main__':
    main()

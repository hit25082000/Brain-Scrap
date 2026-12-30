from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from brain_scrap import AppSettings, CapturePipeline, JobStore, SecretStore, SettingsStore
from brain_scrap.curation import assess, catalog, normalize_title, Note, rank, render
from brain_scrap.desktop.server import create_app
from brain_scrap.models import NoteDraft, ScrapedSource, SourceType


SOURCE = ('Campanhas de anúncios usam testes de criativos com orçamento por conjunto. '
          'Compare a conversão de cada campanha antes de aumentar o investimento diário.')


def entry(name, raw=SOURCE):
    return Note(Path(name+'.md'), dict(title=name, canonical_url=name, tags=['Criativos', 'Anúncios']),
                '# '+name+'\n\n## Resumo\n\nCampanhas de anúncios e criativos', '', raw)


def test_evidence_and_redundancy():
    a = entry('Teste de criativos')
    b = entry('Campanhas de anúncios')
    assert assess(a, [])[:2] == ('Relato','Sinal')
    assert assess(a, [])[3] in SOURCE
    assert assess(a, rank(a, [b]))[1] == 'Redundante'
    assert assess(a, [], True)[0] == 'Pista'
    with pytest.raises(ValueError):
        assess(a, [], passage='not in source')
    assert normalize_title(' ##  Anúncios   com IA | YouTube') == 'Anúncios com IA'


def test_unsupported_summary_and_missing_list_item():
    n = entry('Ganchos virais', 'top 0.1% viral hooks on tiktok right now (copy these)')
    n.body += '\n\n## Related Concepts\n- [[Inexistente]]'
    doc = render(n, [], 'Marketing')
    assert 'Pista' in doc and '## Resumo' not in doc and 'Inexistente' not in doc
    assert n.raw in doc
    n = entry('13 dicas para campanhas')
    n.body += '\n## Dicas\n' + '\n'.join(f'{i}. dica' for i in range(1,13))
    assert assess(n, [])[0] == 'Pista'
    n.body += '\n13. conferir a fonte'
    assert assess(n, [])[0] == 'Relato'


def test_capture_and_personal_record(tmp_path):
    store=SettingsStore(tmp_path)
    settings=AppSettings()
    settings.obsidian.vault_path=str(tmp_path)
    store.save(settings)
    jobs=JobStore(tmp_path)
    secrets=SecretStore(tmp_path)

    def scrape(url):
        return ScrapedSource(url=url, canonical_url=url, source_type=SourceType.web,
                             text=SOURCE, title='Campanhas e anúncios '+url.split('/')[-1])

    def format_note(source, existing_categories):
        return NoteDraft(title=source.title, category='Marketing', tags=['Criativos'],
                         related_concepts=['Inexistente'], summary='Resultados de campanhas e anúncios')

    pipeline=CapturePipeline(settings,secrets,jobs,SimpleNamespace(scrape=scrape),
                             formatter=SimpleNamespace(format=format_note))
    try:
        for i in range(10):
            job=pipeline.capture_url('https://example.org/'+str(i))
            assert job.status=='completed',job.error
            if i<9:
                assert job.category=='Marketing'
        assert job.category.startswith('Marketing/')
        assert len(list(Path(job.saved_path).parent.glob('*.md')))==10
        assert len(list((tmp_path/'.brain-scrap-backups').glob('*.zip')))==1
        assert all(Path(j.saved_path).is_file() and j.category==job.category for j in jobs.list_jobs())
        path=Path(job.saved_path)
        text=path.read_text('utf8')
        assert job.signal_label=='Redundante' and 'Inexistente' not in text
        assert '[[' in text and len(list(catalog(tmp_path/'Domain')))==10
        client=TestClient(create_app(pipeline,store,secrets,jobs),base_url='http://127.0.0.1:18765')
        url='/api/jobs/'+job.id+'/test'
        data={'action':'Comparei dois anúncios','result':'Sem aumento de conversões'}
        assert client.post(url,json={**data,'result':' '}).status_code==400
        assert client.post(url,json=data,headers={'origin':'https://other.example'}).status_code==403
        assert path.read_text('utf8')==text
        assert client.post(url,json=data).status_code==200
        assert jobs.get_job(job.id).confidence_label=='Testado por mim'
        updated=path.read_text('utf8')
        assert data['result'] in updated and SOURCE in updated
        assert pipeline.capture_url(job.url).confidence_label=='Testado por mim'
    finally:
        pipeline.shutdown()

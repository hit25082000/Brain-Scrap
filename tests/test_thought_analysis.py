from uuid import uuid4
from pathlib import Path

import pytest

from brain_scrap.db import JobStore


def test_unconventionally_placed_explicitly_typed_target_and_arbitrary_note(tmp_path):
    from brain_scrap.storage.personal_notes import resolve_links
    from brain_scrap.thought_analysis import _inventory
    (tmp_path / 'Diversos').mkdir()
    (tmp_path / 'Diversos' / 'Aurora.md').write_text('# Projeto Aurora\nCadastro inicial para clientes.', encoding='utf-8')
    (tmp_path / 'Diversos' / 'Caderno.md').write_text('# Caderno\nProjeto é uma palavra nesta nota pessoal.', encoding='utf-8')
    targets, _, _ = _inventory(tmp_path)
    assert 'Diversos/Aurora.md' in targets and 'Diversos/Caderno.md' not in targets
    assert resolve_links(tmp_path, 'Aurora e Caderno') == ['[[Diversos/Aurora]]']


def test_invalid_item_is_discarded_without_losing_valid_items(tmp_path):
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import SettingsStore
    from brain_scrap.storage.personal_notes import save_thought
    from brain_scrap.thought_analysis import ThoughtAnalyzer
    vault = tmp_path / 'vault'; (vault / 'Temas').mkdir(parents=True)
    (vault / 'Temas' / 'Onboarding.md').write_text('Cadastro inicial.', encoding='utf-8')
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    body = 'Uma ideia é reduzir perguntas.'; sid = str(uuid4()); jobs = JobStore(tmp_path)
    jobs.reserve_thought(sid, str(vault.resolve()), body, '')
    thought, _ = save_thought(settings.obsidian, sid, body)
    jobs.finish_thought(sid, thought.relative_to(vault).as_posix()); before = thought.read_bytes()
    class Fake:
        def __init__(self, *_): pass
        def embed(self, texts): return [[1., 0.] for _ in texts]
        def analyze(self, text, candidates):
            return {'roles': [{'role': 'ideia', 'evidence': body}],
                    'links': [{'path': 'Temas/Onboarding.md', 'evidence': 'Cadastro inicial.'}], 'themes': []}
    ThoughtAnalyzer(SettingsStore(tmp_path), jobs, client_factory=Fake).run_once()
    assert jobs.get_analysis(sid)[4] == 'completed'
    result = thought.read_text(encoding='utf-8')
    assert '- ideia' in result and '[[Temas/Onboarding]]' not in result


def test_incidental_title_is_removed_but_alias_and_distinct_note_are_preserved(tmp_path):
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import SettingsStore
    from brain_scrap.storage.personal_notes import save_thought
    from brain_scrap.thought_analysis import ThoughtAnalyzer
    vault = tmp_path / 'vault'; (vault / 'Temas').mkdir(parents=True)
    (vault / 'Temas' / 'Onboarding.md').write_text('---\naliases: [Integração de clientes]\n---\nPrimeiro acesso de novos clientes.', encoding='utf-8')
    (vault / 'Temas' / 'Financeiro.md').write_text('Receitas e despesas.', encoding='utf-8')
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    body = 'Vi Financeiro no menu. Integração de clientes: uma ideia é simplificar o primeiro acesso de novos clientes para melhorar sua experiência inicial.'
    sid = str(uuid4()); jobs = JobStore(tmp_path); jobs.reserve_thought(sid, str(vault.resolve()), body, '')
    thought, _ = save_thought(settings.obsidian, sid, body); jobs.finish_thought(sid, thought.relative_to(vault).as_posix())
    class Fake:
        def __init__(self, *_): pass
        def analyze(self, text, candidates):
            evidence = text.split('. ', 1)[1]
            return {'roles':[{'role':'ideia','evidence':evidence}], 'links':[{'path':'Temas/Onboarding.md','evidence':evidence}], 'themes':[{'name':'Primeiro acesso de novos clientes','evidence':evidence,'developed':True}]}
    ThoughtAnalyzer(SettingsStore(tmp_path), jobs, client_factory=Fake).run_once()
    result = thought.read_text(encoding='utf-8')
    assert jobs.get_analysis(sid)[4] == 'completed'
    assert '[[Temas/Onboarding]]' in result and '[[Temas/Financeiro]]' not in result
    assert '[[Temas/Primeiro acesso de novos clientes]]' not in result and body in result


def test_analysis_queue_is_durable_and_vault_scoped(tmp_path):
    jobs = JobStore(tmp_path)
    sid = str(uuid4()); vault = str((tmp_path / 'vault').resolve())
    jobs.reserve_thought(sid, vault, 'texto', '')
    jobs.finish_thought(sid, 'thoughts/a.md')
    assert jobs.pending_analysis(vault)[0][:4] == (sid, vault, 'thoughts/a.md', None)
    assert jobs.pending_analysis(str(tmp_path / 'outro')) == []
    restarted = JobStore(tmp_path)
    assert restarted.pending_analysis(vault)[0][0] == sid
    restarted.set_analysis_status(sid, 'completed')
    assert restarted.pending_analysis(vault) == []
    assert restarted.get_thought(sid)[4] == 'completed'


def test_codex_model_ids_are_validated_and_grounded_to_snapshot(monkeypatch):
    from brain_scrap.codex_analysis import CodexAnalysis
    local = CodexAnalysis('gpt-6-luna')
    monkeypatch.setattr(local, 'generate', lambda prompt, schema: {'roles':[{'role':'ideia','segment_id':1}, {'role':'tarefa','segment_id':99}], 'links':[{'target_id':1,'segment_id':1}, {'target_id':9,'segment_id':1}, {'target_id':1,'segment_id':True}], 'themes':[{'name':'Assunto','segment_id':0}]})
    answer = local.analyze('Uma ideia real. Outro trecho.', [{'path':'Temas/A.md','title':'A','excerpt':'assunto'}])
    assert answer == {'roles':[{'role':'ideia','evidence':'Uma ideia real.'}], 'links':[{'path':'Temas/A.md','evidence':'Uma ideia real.'}], 'themes':[]}


def test_structured_analysis_with_codex_stub_and_temporary_vault(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import CapturePipeline, SettingsStore
    from brain_scrap.secrets import SecretStore
    from brain_scrap.desktop.server import create_app
    from brain_scrap.thought_analysis import ThoughtAnalyzer
    from brain_scrap.codex_analysis import CodexAnalysis
    vault = tmp_path / 'vault'; (vault / 'Temas').mkdir(parents=True); (vault / 'Projetos').mkdir()
    (vault / 'Temas' / 'Onboarding.md').write_text('---\naliases: [Integração]\n---\nCadastro inicial para primeiro acesso.', encoding='utf-8')
    (vault / 'Temas' / 'Financeiro.md').write_text('Receitas e despesas.', encoding='utf-8')
    (vault / 'Projetos' / 'Vizinho.md').write_text('Cadastro inicial. [[Temas/Onboarding]] [[Temas/Financeiro]]', encoding='utf-8')
    note = 'Uma ideia é testar um roteiro curto. Ficou decidido manter o vídeo atual. Amanhã vou preparar a comparação. Reduzir de cinco para duas as perguntas do cadastro inicial para que mais pessoas cheguem ao primeiro uso.'
    calls = []
    def generate(self, prompt, schema):
        import json
        calls.append(prompt); payload = json.loads(prompt.split('\n',1)[1]); ids = {v['title']:v['id'] for v in payload['alvos']}
        return {'roles':[{'role':'ideia','segment_id':1},{'role':'decisão','segment_id':2},{'role':'tarefa','segment_id':3}], 'links':[{'target_id':ids['Onboarding'],'segment_id':4}], 'themes':[{'name':'Ativação inicial','segment_id':4}]}
    monkeypatch.setattr(CodexAnalysis, 'generate', generate)
    settings = AppSettings(); settings.thought_analysis.model = "gpt-6.1-terra"; settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); pipe = CapturePipeline(SettingsStore(tmp_path), SecretStore(tmp_path), jobs)
    client = TestClient(create_app(pipe, SettingsStore(tmp_path), SecretStore(tmp_path), jobs), base_url='http://localhost')
    try:
        sid = str(uuid4()); result = client.post('/api/quick-notes', json={'id':sid,'body':note}); assert result.status_code == 201
        path = vault / result.json()['path']; path.write_text(path.read_text(encoding='utf-8') + '\nEdição livre preservada.\n', encoding='utf-8')
        ThoughtAnalyzer(SettingsStore(tmp_path), jobs).run_once()
        content = path.read_text(encoding='utf-8')
        assert jobs.get_analysis(sid)[4] == 'completed' and all('- ' + r in content for r in ('ideia','decisão','tarefa'))
        assert '[[Temas/Onboarding]]' in content and '[[Temas/Financeiro]]' not in content and 'Edição livre preservada.' in content
        assert calls and len(calls[0]) < 20000
    finally: pipe.shutdown()


@pytest.mark.parametrize('legacy', [False, True])
def test_scrap_analysis_preserves_user_edits_and_updates_both(tmp_path, monkeypatch, legacy):
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import CapturePipeline, SettingsStore
    from brain_scrap.secrets import SecretStore
    from brain_scrap.models import CaptureJob, JobStatus
    from brain_scrap.thought_analysis import ThoughtAnalyzer
    from fastapi.testclient import TestClient
    from brain_scrap.desktop.server import create_app
    vault = tmp_path / 'vault'; (vault / 'Domain').mkdir(parents=True); (vault / 'Temas').mkdir()
    (vault / 'Temas' / 'Onboarding.md').write_text('Cadastro inicial simplificado', encoding='utf-8')
    scrap = vault / 'Domain' / 'fonte.md'; scrap.write_text('---\ntitle: Fonte\n---\n\nFonte original\n', encoding='utf-8')
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); pipe = CapturePipeline(SettingsStore(tmp_path), SecretStore(tmp_path), jobs)
    monkeypatch.setattr(pipe, '_format_user_note', lambda n, _: n)
    job = CaptureJob(url='https://example.org/a', status=JobStatus.completed, storage_id='obsidian', saved_path=str(scrap)); jobs.create_job(job)
    sid = str(uuid4()); text = 'Uma ideia é reduzir perguntas do cadastro inicial para facilitar o primeiro uso.'
    try:
        pipe.add_note_to_job(job.id, text, sid)
        with jobs._lock, jobs._db:
            jobs._db.execute('DELETE FROM thought_analysis WHERE id=?', (sid,))
        thought = next((vault / 'thoughts').glob('*.md'))
        with thought.open('ab') as f: f.write(b'\nTexto pessoal\r\nLinha preservada\n')
        if legacy:
            old = scrap.read_text(encoding='utf-8').replace('<!-- brain-scrap:links:start -->\n', '').replace('<!-- brain-scrap:links:end -->\n', '')
            scrap.write_text(old, encoding='utf-8')
        with scrap.open('a', encoding='utf-8') as f: f.write('\nEdição no scrap.\n')
        class Fake:
            def __init__(self, *_): pass
            def embed(self, texts): return [[1., 0.] for _ in texts]
            def analyze(self, body, candidates):
                return {'roles':[{'role':'ideia','evidence':'Uma ideia é reduzir perguntas'}], 'links':[{'path':'Temas/Onboarding.md','evidence':'reduzir perguntas do cadastro inicial'}], 'themes':[]}
        analyzer = ThoughtAnalyzer(SettingsStore(tmp_path), jobs, client_factory=Fake)
        analyzer.run_once()
        assert jobs.get_analysis(sid)[4] == 'completed'
        thought_content = thought.read_text(encoding='utf-8'); scrap_content = scrap.read_text(encoding='utf-8')
        assert '- ideia' in thought_content and '[[Temas/Onboarding]]' in thought_content and '[[Temas/Onboarding]]' in scrap_content
        assert b'\nTexto pessoal\r\nLinha preservada\n' in thought.read_bytes()
        assert 'Edição no scrap.' in scrap_content and 'Fonte original' in scrap_content
        client = TestClient(create_app(pipe, SettingsStore(tmp_path), SecretStore(tmp_path), jobs), base_url='http://localhost')
        assert client.get('/api/jobs').json()[0]['thought_analysis'][0]['status'] == 'completed'
    finally:
        pipe.shutdown()


def test_analysis_defers_concurrent_edits_and_vault_switch(tmp_path):
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import SettingsStore
    from brain_scrap.storage.personal_notes import save_thought
    from brain_scrap.thought_analysis import ThoughtAnalyzer
    vault = tmp_path / 'one'; vault.mkdir(); other = tmp_path / 'two'; other.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    store = SettingsStore(tmp_path); jobs = JobStore(tmp_path)
    sid = str(uuid4()); body = 'Uma ideia para melhorar o primeiro cadastro.'
    jobs.reserve_thought(sid, str(vault.resolve()), body, '')
    thought, _ = save_thought(settings.obsidian, sid, body)
    jobs.finish_thought(sid, thought.relative_to(vault).as_posix())
    class EditDuringAnalysis:
        def __init__(self, *_): pass
        def embed(self, texts): return [[1.,0.] for _ in texts]
        def analyze(self, text, candidates):
            with thought.open('a', encoding='utf-8') as f: f.write('\nNova edição humana.\n')
            return {'roles':[{'role':'ideia','evidence':'Uma ideia'}], 'links':[], 'themes':[]}
    analyzer = ThoughtAnalyzer(store, jobs, client_factory=EditDuringAnalysis)
    analyzer.run_once()
    assert jobs.get_analysis(sid)[4] == 'error' and 'Nova edição humana.' in thought.read_text(encoding='utf-8')
    class ChangeModel(EditDuringAnalysis):
        def analyze(self, text, candidates):
            updated = store.load(); updated.thought_analysis.model = 'gpt-6-luna'; store.save(updated)
            return {'roles':[{'role':'ideia','evidence':'Uma ideia'}], 'links':[], 'themes':[]}
    analyzer.client_factory = ChangeModel; before = thought.read_bytes(); analyzer.run_once()
    assert thought.read_bytes() == before and jobs.get_analysis(sid)[4] == 'error'
    original_settings = store.load(); original_settings.thought_analysis.model = 'gpt-6.1-terra'; store.save(original_settings)
    class ChangeVault(EditDuringAnalysis):
        def analyze(self, text, candidates):
            updated = store.load(); updated.obsidian.vault_path = str(other); store.save(updated)
            return {'roles':[{'role':'ideia','evidence':'Uma ideia'}], 'links':[], 'themes':[]}
    analyzer.client_factory = ChangeVault; before = thought.read_bytes(); analyzer.run_once()
    assert thought.read_bytes() == before and not list(other.rglob('*.md')) and jobs.get_analysis(sid)[4] == 'error'


def test_codex_analysis_only_accepts_supported_models():
    from brain_scrap.codex_analysis import CodexAnalysis
    with pytest.raises(ValueError): CodexAnalysis('remote-vendor')
    with pytest.raises(ValueError): CodexAnalysis('qwen2.5:3b')
    assert CodexAnalysis('gpt-6-luna').model == 'gpt-6-luna'


def test_codex_discards_turn_that_attempts_tool_use():
    import queue
    from brain_scrap.codex_analysis import _completed_json
    events = queue.Queue()
    events.put({'type': 'item.started', 'item': {'type': 'mcp_tool_call'}})
    events.put({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': '{}'}})
    events.put({'type': 'turn.completed'})
    with pytest.raises(RuntimeError, match='ferramenta'):
        _completed_json(events, None, 1)


def test_ambiguous_alias_completed_task_and_existing_theme_abstain(tmp_path):
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import SettingsStore
    from brain_scrap.storage.personal_notes import save_thought
    from brain_scrap.thought_analysis import ThoughtAnalyzer
    vault = tmp_path / 'vault'; (vault / 'Projetos').mkdir(parents=True); (vault / 'Temas').mkdir()
    for name in ('Alfa', 'Amora'):
        (vault / 'Projetos' / (name + '.md')).write_text('---\naliases: [AA]\n---\nCadastro inicial', encoding='utf-8')
    (vault / 'Temas' / 'Onboarding.md').write_text('---\naliases: [Integração]\n---\nCadastro inicial', encoding='utf-8')
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    body = 'Concluí a tarefa anterior. Ainda não foi decidido o investimento. Projeto AA discute simplificar as perguntas do cadastro inicial para facilitar o primeiro acesso.'
    sid = str(uuid4()); jobs = JobStore(tmp_path)
    jobs.reserve_thought(sid, str(vault.resolve()), body, '')
    path, _ = save_thought(settings.obsidian, sid, body); jobs.finish_thought(sid, path.relative_to(vault).as_posix())
    class Fake:
        def __init__(self, *_): pass
        def embed(self, texts): return [[1.,0.] for _ in texts]
        def analyze(self, text, candidates):
            return {'roles':[{'role':'tarefa','evidence':'Concluí a tarefa anterior'}, {'role':'decisão','evidence':'Ainda não foi decidido o investimento'}],
                    'links':[{'path':'Projetos/Alfa.md','evidence':'Projeto AA discute simplificar as perguntas'}],
                    'themes':[{'name':'Integracao', 'evidence':'simplificar as perguntas do cadastro inicial para facilitar o primeiro acesso', 'developed':True}]}
    analyzer = ThoughtAnalyzer(SettingsStore(tmp_path), jobs, client_factory=Fake)
    analyzer.run_once()
    assert jobs.get_analysis(sid)[4] == 'completed'
    text = path.read_text(encoding='utf-8')
    assert 'papeis: []' in text and '[[Projetos/Alfa]]' not in text and '[[Projetos/Amora]]' not in text
    assert '[[Temas/Onboarding]]' in text and not (vault / 'Temas' / 'Integracao.md').exists()


def test_worker_automatically_retries_when_codex_returns(tmp_path, monkeypatch):
    import time
    from fastapi.testclient import TestClient
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import CapturePipeline, SettingsStore
    from brain_scrap.secrets import SecretStore
    from brain_scrap.desktop.server import create_app
    from brain_scrap.codex_analysis import CodexAnalysis
    vault = tmp_path / 'vault'; vault.mkdir(); available = [False]
    def generate(self, prompt, schema):
        if not available[0]: raise RuntimeError('indisponível')
        return {'roles':[{'role':'ideia','segment_id':1}], 'links':[], 'themes':[]}
    monkeypatch.setattr(CodexAnalysis, 'generate', generate)
    settings = AppSettings(); settings.thought_analysis.model = "gpt-6.1-terra"; settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); pipe = CapturePipeline(SettingsStore(tmp_path), SecretStore(tmp_path), jobs)
    app = create_app(pipe, SettingsStore(tmp_path), SecretStore(tmp_path), jobs); app.state.thought_analyzer.interval = .1; sid = str(uuid4())
    try:
        with TestClient(app, base_url='http://localhost') as client:
            assert client.post('/api/quick-notes', json={'id':sid,'body':'Uma ideia simples para testar.'}).status_code == 201
            for _ in range(100):
                status = client.get('/api/quick-notes/' + sid).json()['analysis_status']
                if status == 'error': break
                time.sleep(.05)
            assert status == 'error'; available[0] = True
            for _ in range(200):
                status = client.get('/api/quick-notes/' + sid).json()['analysis_status']
                if status == 'completed': break
                time.sleep(.05)
            assert status == 'completed' and len(list((vault / 'thoughts').glob('*.md'))) == 1
    finally: pipe.shutdown()


def test_quick_note_ui_shows_codex_analysis_recovery(tmp_path, monkeypatch):
    import socket, threading, time, uvicorn
    from playwright.sync_api import sync_playwright, expect
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import CapturePipeline, SettingsStore
    from brain_scrap.secrets import SecretStore
    from brain_scrap.desktop.server import create_app
    from brain_scrap.codex_analysis import CodexAnalysis
    vault = tmp_path / 'vault'; vault.mkdir(); available = [False]
    def generate(self, prompt, schema):
        if not available[0]: raise RuntimeError('indisponível')
        return {'roles':[{'role':'ideia','segment_id':1}], 'links':[], 'themes':[]}
    monkeypatch.setattr(CodexAnalysis, 'generate', generate)
    settings = AppSettings(); settings.thought_analysis.model = "gpt-6.1-terra"; settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); pipe = CapturePipeline(SettingsStore(tmp_path), SecretStore(tmp_path), jobs)
    app = create_app(pipe, SettingsStore(tmp_path), SecretStore(tmp_path), jobs); app.state.thought_analyzer.interval = 2
    sock = socket.socket(); sock.bind(('127.0.0.1',0)); sock.listen(128); port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level='error')); thread = threading.Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True); thread.start()
    try:
        for _ in range(100):
            if server.started: break
            time.sleep(.05)
        assert server.started
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='msedge', headless=True)
            page = browser.new_page(); page.goto(f'http://127.0.0.1:{port}/nota-rapida')
            page.locator('#body').fill('Uma ideia simples para testar.'); page.locator('#quick-note-form button').click()
            expect(page.locator('#status')).to_contain_text('indisponível', timeout=20000); available[0] = True
            expect(page.locator('#status')).to_contain_text('Análise concluída', timeout=20000); browser.close()
    finally:
        server.should_exit = True; thread.join(timeout=10); sock.close(); pipe.shutdown()


def test_scrap_edit_and_interrupted_second_write_are_retried(tmp_path, monkeypatch):
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import CapturePipeline, SettingsStore
    from brain_scrap.secrets import SecretStore
    from brain_scrap.models import CaptureJob, JobStatus
    from brain_scrap.thought_analysis import ThoughtAnalyzer
    import brain_scrap.thought_analysis as analysis_module
    vault = tmp_path / 'vault'; (vault / 'Domain').mkdir(parents=True); (vault / 'Temas').mkdir()
    (vault / 'Temas' / 'Onboarding.md').write_text('cadastro inicial', encoding='utf-8')
    scrap = vault / 'Domain' / 'fonte.md'; scrap.write_text('---\ntitle: Fonte\n---\n\nFonte original\n', encoding='utf-8')
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); pipe = CapturePipeline(SettingsStore(tmp_path), SecretStore(tmp_path), jobs)
    monkeypatch.setattr(pipe, '_format_user_note', lambda n, _: n)
    job = CaptureJob(url='https://example.org/a', status=JobStatus.completed, storage_id='obsidian', saved_path=str(scrap)); jobs.create_job(job)
    sid = str(uuid4()); pipe.add_note_to_job(job.id, 'Uma ideia para simplificar o cadastro inicial.', sid)
    thought = next((vault / 'thoughts').glob('*.md')); before = thought.read_bytes()
    class Fake:
        edit = True
        def __init__(self, *_): pass
        def embed(self, texts): return [[1.,0.] for _ in texts]
        def analyze(self, body, candidates):
            if self.edit:
                with scrap.open('a', encoding='utf-8') as f: f.write('\nEdição simultânea.\n')
                Fake.edit = False
            return {'roles':[{'role':'ideia','evidence':'Uma ideia'}], 'links':[{'path':'Temas/Onboarding.md','evidence':'simplificar o cadastro inicial'}], 'themes':[]}
    analyzer = ThoughtAnalyzer(SettingsStore(tmp_path), jobs, client_factory=Fake)
    try:
        analyzer.run_once()
        assert jobs.get_analysis(sid)[4] == 'error' and thought.read_bytes() == before
        assert 'Edição simultânea.' in scrap.read_text(encoding='utf-8')
        real = analysis_module._atomic_write
        def fail_scrap(path, payload):
            if path == scrap:
                monkeypatch.setattr(analysis_module, '_atomic_write', real)
                raise OSError('falha simulada entre arquivos')
            return real(path, payload)
        monkeypatch.setattr(analysis_module, '_atomic_write', fail_scrap)
        analyzer.run_once()
        assert jobs.get_analysis(sid)[4] == 'error'
        assert '[[Temas/Onboarding]]' in thought.read_text(encoding='utf-8')
        analyzer.run_once()
        assert jobs.get_analysis(sid)[4] == 'completed'
        assert '[[Temas/Onboarding]]' in scrap.read_text(encoding='utf-8')
        assert 'Edição simultânea.' in scrap.read_text(encoding='utf-8')
        assert len(list((vault / 'thoughts').glob('*.md'))) == 1
    finally:
        pipe.shutdown()


def test_user_authored_management_markers_are_never_overwritten(tmp_path):
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import SettingsStore
    from brain_scrap.storage.personal_notes import save_thought
    from brain_scrap.thought_analysis import ThoughtAnalyzer
    vault = tmp_path / 'vault'; vault.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); sid = str(uuid4())
    body = 'Texto do usuário.\n<!-- brain-scrap:links:start -->\nConteúdo pessoal\n<!-- brain-scrap:links:end -->'
    jobs.reserve_thought(sid, str(vault.resolve()), body, '')
    thought, _ = save_thought(settings.obsidian, sid, body); jobs.finish_thought(sid, thought.relative_to(vault).as_posix())
    before = thought.read_bytes()
    class Fake:
        def __init__(self, *_): pass
        def embed(self, texts): return [[1.,0.] for _ in texts]
        def analyze(self, text, candidates): return {'roles':[], 'links':[], 'themes':[]}
    ThoughtAnalyzer(SettingsStore(tmp_path), jobs, client_factory=Fake).run_once()
    assert jobs.get_analysis(sid)[4] == 'error' and thought.read_bytes() == before


def test_reanalysis_reads_user_edit_after_conflict_and_restart(tmp_path):
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import SettingsStore
    from brain_scrap.storage.personal_notes import save_thought
    from brain_scrap.thought_analysis import ThoughtAnalyzer
    vault = tmp_path / 'vault'; vault.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); sid = str(uuid4()); body = 'Uma ideia inicial.'
    jobs.reserve_thought(sid, str(vault.resolve()), body, '')
    path, _ = save_thought(settings.obsidian, sid, body); jobs.finish_thought(sid, path.relative_to(vault).as_posix())
    seen = []
    class Fake:
        change = True
        def __init__(self, *_): pass
        def embed(self, texts): return [[1.,0.] for _ in texts]
        def analyze(self, text, candidates):
            seen.append(text)
            if self.change:
                with path.open('a', encoding='utf-8') as f: f.write('\nEdição depois do envio.\n')
                Fake.change = False
            return {'roles':[{'role':'ideia','evidence':'Uma ideia inicial'}], 'links':[], 'themes':[]}
    analyzer = ThoughtAnalyzer(SettingsStore(tmp_path), jobs, client_factory=Fake)
    analyzer.run_once(); assert jobs.get_analysis(sid)[4] == 'error'
    restarted_jobs = JobStore(tmp_path)
    analyzer = ThoughtAnalyzer(SettingsStore(tmp_path), restarted_jobs, client_factory=Fake)
    analyzer.run_once()
    assert restarted_jobs.get_analysis(sid)[4] == 'completed'
    assert 'Edição depois do envio.' in seen[-1] and 'Edição depois do envio.' in path.read_text(encoding='utf-8')


def test_interrupted_analysis_is_resumed_after_restart(tmp_path):
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import SettingsStore
    from brain_scrap.storage.personal_notes import save_thought
    from brain_scrap.thought_analysis import ThoughtAnalyzer
    vault = tmp_path / 'vault'; vault.mkdir()
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); sid = str(uuid4()); body = 'Uma ideia para retomar.'
    jobs.reserve_thought(sid, str(vault.resolve()), body, '')
    thought, _ = save_thought(settings.obsidian, sid, body); jobs.finish_thought(sid, thought.relative_to(vault).as_posix())
    jobs.set_analysis_status(sid, 'analyzing')
    class Fake:
        def __init__(self, *_): pass
        def embed(self, texts): return [[1.,0.] for _ in texts]
        def analyze(self, text, candidates): return {'roles':[{'role':'ideia','evidence':'Uma ideia'}], 'links':[], 'themes':[]}
    restarted = JobStore(tmp_path)
    ThoughtAnalyzer(SettingsStore(tmp_path), restarted, client_factory=Fake).run_once()
    assert restarted.get_analysis(sid)[4] == 'completed' and '- ideia' in thought.read_text(encoding='utf-8')
    assert len(list((vault / 'thoughts').glob('*.md'))) == 1


def test_scrap_edit_between_two_writes_is_not_overwritten(tmp_path, monkeypatch):
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import CapturePipeline, SettingsStore
    from brain_scrap.secrets import SecretStore
    from brain_scrap.models import CaptureJob, JobStatus
    from brain_scrap.thought_analysis import ThoughtAnalyzer
    import brain_scrap.thought_analysis as module
    vault = tmp_path / 'vault'; (vault / 'Domain').mkdir(parents=True)
    scrap = vault / 'Domain' / 'fonte.md'; scrap.write_text('---\ntitle: Fonte\n---\n\nFonte original\n', encoding='utf-8')
    settings = AppSettings(); settings.obsidian.vault_path = str(vault); settings.save(tmp_path)
    jobs = JobStore(tmp_path); pipe = CapturePipeline(SettingsStore(tmp_path), SecretStore(tmp_path), jobs)
    monkeypatch.setattr(pipe, '_format_user_note', lambda n, _: n)
    job = CaptureJob(url='https://example.org/a', status=JobStatus.completed, storage_id='obsidian', saved_path=str(scrap)); jobs.create_job(job)
    sid = str(uuid4()); pipe.add_note_to_job(job.id, 'Uma ideia simples.', sid)
    thought = next((vault / 'thoughts').glob('*.md'))
    class Fake:
        def __init__(self, *_): pass
        def embed(self, texts): return [[1.,0.] for _ in texts]
        def analyze(self, body, candidates): return {'roles':[{'role':'ideia','evidence':'Uma ideia'}], 'links':[], 'themes':[]}
    analyzer = ThoughtAnalyzer(SettingsStore(tmp_path), jobs, client_factory=Fake)
    real = module._atomic_write
    def edit_between(path, payload):
        real(path, payload)
        if path == thought:
            monkeypatch.setattr(module, '_atomic_write', real)
            with scrap.open('a', encoding='utf-8') as f: f.write('\nEdição após primeira gravação.\n')
    monkeypatch.setattr(module, '_atomic_write', edit_between)
    try:
        analyzer.run_once()
        assert jobs.get_analysis(sid)[4] == 'error'
        assert 'Edição após primeira gravação.' in scrap.read_text(encoding='utf-8')
        analyzer.run_once()
        assert jobs.get_analysis(sid)[4] == 'completed'
        assert 'Edição após primeira gravação.' in scrap.read_text(encoding='utf-8')
    finally: pipe.shutdown()


def test_legacy_ollama_settings_migrate_without_reusing_index(tmp_path):
    import json
    from brain_scrap.config import AppSettings
    from brain_scrap.pipeline import SettingsStore
    from brain_scrap.storage.personal_notes import save_thought
    from brain_scrap.thought_analysis import ThoughtAnalyzer
    settings = AppSettings.model_validate({'thought_analysis': {'model':'qwen2.5:3b','ollama_url':'http://127.0.0.1:11434','embedding_model':'nomic-embed-text'}})
    assert settings.thought_analysis.model == 'gpt-6.1-terra'
    assert set(settings.thought_analysis.model_dump()) == {'model'}
    vault = tmp_path / 'vault'; vault.mkdir(); settings.obsidian.vault_path = str(vault)
    legacy = settings.model_dump(); legacy['thought_analysis'] = {'model':'qwen2.5:3b','ollama_url':'http://127.0.0.1:11434','embedding_model':'nomic-embed-text'}
    (tmp_path / 'settings.json').write_text(json.dumps(legacy), encoding='utf-8')
    jobs = JobStore(tmp_path); sid = str(uuid4()); body = 'Uma ideia recuperada.'
    jobs.reserve_thought(sid, str(vault.resolve()), body, '')
    path, _ = save_thought(settings.obsidian, sid, body); jobs.finish_thought(sid, path.relative_to(vault).as_posix())
    class Fake:
        def __init__(self, model): assert model == 'gpt-6.1-terra'
        def analyze(self, text, candidates): return {'roles':[{'role':'ideia','evidence':body}], 'links':[], 'themes':[]}
    ThoughtAnalyzer(SettingsStore(tmp_path), jobs, client_factory=Fake).run_once()
    assert jobs.get_analysis(sid)[4] == 'completed' and '- ideia' in path.read_text(encoding='utf-8')


def test_local_retrieval_excludes_symlink_outside_vault(tmp_path):
    from brain_scrap.thought_analysis import _inventory, _local_candidates
    vault = tmp_path / 'vault'; vault.mkdir(); outside = tmp_path / 'outside.md'; outside.write_text('cadastro inicial', encoding='utf-8')
    try: (vault / 'link.md').symlink_to(outside)
    except OSError: pytest.skip('Criação de link simbólico indisponível')
    targets, names, _ = _inventory(vault)
    assert not _local_candidates(vault, 'cadastro inicial', targets, names)

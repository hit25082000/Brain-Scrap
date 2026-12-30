"""Manual, opt-in real Codex subscription check with synthetic data only."""
import json
import os
import sys
import time
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from brain_scrap.config import AppSettings
from brain_scrap.db import JobStore
from brain_scrap.desktop.server import create_app
from brain_scrap.pipeline import CapturePipeline, SettingsStore
from brain_scrap.secrets import SecretStore
from brain_scrap.thought_analysis import ThoughtAnalyzer
from brain_scrap.codex_analysis import CodexAnalysis

sys.stdout.reconfigure(encoding='utf-8')
root = Path(sys.argv[1]).resolve()
if root.exists() and (not root.is_dir() or any(root.iterdir())):
    raise SystemExit('Escolha um diretório novo ou vazio para a homologação sintética.')
root.mkdir(parents=True, exist_ok=True)
vault = root / 'vault'
(vault / 'Temas').mkdir(parents=True, exist_ok=True)
(vault / 'Projetos').mkdir(exist_ok=True)
(vault / 'Temas' / 'Onboarding.md').write_text('---\naliases: [Integração de clientes]\n---\nOnboarding: cadastro inicial de novos clientes, redução de perguntas, primeiro acesso e ativação no produto.', encoding='utf-8')
(vault / 'Temas' / 'Financeiro.md').write_text('Finanças: receitas, despesas, faturamento, orçamento e pagamentos.', encoding='utf-8')
(vault / 'Projetos' / 'Cadastro.md').write_text('O cadastro inicial deve facilitar o primeiro acesso. [[Temas/Onboarding]] [[Temas/Financeiro]]', encoding='utf-8')
for name in ('Alfa', 'Amora'):
    (vault / 'Projetos' / (name + '.md')).write_text('---\naliases: [AA]\n---\nProjeto fictício de pesquisa.', encoding='utf-8')
settings = AppSettings(); settings.obsidian.vault_path = str(vault)
settings.thought_analysis.model = os.environ.get('BRAIN_SCRAP_TEST_MODEL', settings.thought_analysis.model)
settings.save(root)
jobs = JobStore(root); store = SettingsStore(root)
pipe = CapturePipeline(store, SecretStore(root), jobs)
client = TestClient(create_app(pipe, store, SecretStore(root), jobs), base_url='http://localhost')
class TracedCodex(CodexAnalysis):
    def analyze(self, text, candidates):
        result = super().analyze(text, candidates)
        print('proposta', json.dumps({'candidates': candidates, 'result': result}, ensure_ascii=False), flush=True)
        return result

analyzer = ThoughtAnalyzer(store, jobs, client_factory=TracedCodex)
print('modelo', settings.thought_analysis.model, flush=True)
fixture = json.loads((Path(__file__).parent / 'fixtures' / 'thought_semantic_validation.json').read_text(encoding='utf-8'))
cases = {group + '/' + item['id']: item['text'] for group in ('initial','independent') for item in fixture[group]}
for name, body in cases.items():
    if len(sys.argv) > 2 and name not in sys.argv[2:]: continue
    sid = str(uuid4()); before = time.monotonic()
    response = client.post('/api/quick-notes', json={'id': sid, 'body': body})
    print('salvo', name, response.status_code, flush=True)
    if response.status_code != 201: print(response.text, flush=True); continue
    analyzer.run_once()
    state = jobs.get_analysis(sid)
    text = (vault / response.json()['path']).read_text(encoding='utf-8')
    print(json.dumps({'case': name, 'status': state[4], 'error': state[5], 'seconds': round(time.monotonic()-before, 2), 'markdown': text, 'files': sorted(p.relative_to(vault).as_posix() for p in vault.rglob('*.md'))}, ensure_ascii=False), flush=True)
pipe.shutdown()

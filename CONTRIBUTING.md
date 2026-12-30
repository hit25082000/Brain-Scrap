# Contribuição e validação

Instale o projeto editável como no README. Para reproduzir as verificações no Windows x64, use uma cópia temporária, um perfil novo, Python 3.13, Node 22 e Edge. Não use dados pessoais ou chaves. Os testes de IA usam simuladores. Não execute a homologação manual com uma conta real.

```powershell
$python = ".\.venv\Scripts\python.exe"
$env:BRAIN_SCRAP_COMMUNITY_DIR = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
$env:BRAIN_TEST_DESKTOP = '1'
& $python -m pytest -q -rs
node --test tests/test_speciality_visor.cjs
& $python -m pip wheel --no-build-isolation --no-deps . -w dist
```

O pacote Python contém os módulos e o painel estático. Mantenha a árvore de fontes para usar a extensão, scripts, lançadores e integração nativa. A suíte pula o teste da DLL se ela ainda não foi compilada e pula casos de busca semântica que exigem pesos locais ausentes. Para testar apenas o primeiro uso, use `& $python -m pytest -q tests/test_community.py tests/test_community_flow.py`.

## Menu nativo opcional

O script de referência usa Visual Studio 2022 Build Tools com MSVC 14.44.35207 x64 e Windows SDK 10.0.26100.0 no local padrão. Para outras versões ajuste os caminhos em `native/explorer_command/build.ps1` e `src/brain_scrap/desktop/win11_menu.py`. Os comandos abaixo criam a DLL, os recursos e o pacote MSIX sem registrar o menu. O segundo comando verifica os pontos de entrada da DLL.

```powershell
& $python -c "from brain_scrap.desktop.win11_menu import build_package; print(build_package())"
& $python -m pytest -q tests/test_win11_menu.py
```

O instalador opcional **Install Win11 Top Menu.bat** altera o registro de pacotes e a confiança em certificado no Windows. Revise o script antes de executá-lo. A remoção do menu usa `--uninstall-win11-menu` ou `--uninstall-explorer-menu` no módulo `brain_scrap`.

## Alterações

Use dados fictícios em casos reproduzíveis. Para experimentar a biblioteca em um cofre descartável execute `& $python scripts/speciality_preview.py --library --novel --local-only` e abra a página informada. Ao propor uma alteração, relate o fluxo, o resultado esperado, o observado e os testes executados. Exclua das contribuições históricos, fontes capturadas, registros, credenciais, binários gerados e pesos.

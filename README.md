# Brain-Scrap Community

Salve páginas, arquivos e pensamentos como notas Markdown no Windows. O histórico mostra o destino, a procedência e o resultado da curadoria. Você pode ler as notas em qualquer editor ou abrir a pasta como cofre do Obsidian.

## Instalação local

Use Windows x64, Python 3.13 com Tk, Edge e PowerShell. O primeiro comando cria um ambiente na pasta extraída. A instalação baixa dependências do Python. Node.js 22 é usado nos testes da extensão e do leitor do Obsidian.

```powershell
py -3.13 -m venv .venv
$python = ".\.venv\Scripts\python.exe"
& $python -m pip install -r requirements-win-py313.lock
& $python -m pip install --no-build-isolation --no-deps -e .
& $python -m pip check
& $python -m brain_scrap --headless-server --open
```

Acesse [o painel local](http://127.0.0.1:18765/). Para usar a bandeja e os atalhos globais, encerre o servidor com Ctrl+C e abra **Launch Brain-Scrap (Console).bat** ou execute `& $python -m brain_scrap --open`. A versão VBS inicia sem console. Evite dois aplicativos disputando os mesmos atalhos.

## Primeira nota sem IA

1. Abra **Salvar arquivo deste computador**. Use **Copiar como caminho** no arquivo [horta.txt](examples/horta.txt) e cole no painel. Pressione Enter. Também é possível salvar uma página pública pelo campo de link.
2. Confira **Capturas e notas**. A nota contém a origem, a data e o conteúdo. Uma nova captura da mesma fonte preserva o original por padrão. **Registrar teste** acrescenta o que você aplicou e o resultado. Remover um item do histórico mantém o arquivo no disco.
3. A pasta inicial é `%APPDATA%\Brain-Scrap Community\Notas`. As capturas ficam sob `Domain`. Para mudar, clique em **Alterar pasta**, indique um cofre existente e salve. As notas antigas permanecem na pasta anterior. Em outro computador, caminhos locais da fonte podem deixar de funcionar.
4. Em **Biblioteca de especialidades → Regras de revisão**, escolha pastas incluídas e excluídas. Revise as sugestões e a prévia das mudanças antes de aplicar um lote. Teste primeiro em uma cópia pequena e mantenha backup. Busca lexical disponível sem modelos.

No painel, **Escolher captura** oferece Markdown, referência de design com prévia e ZIP, captura automática, transcrição, arquivo de post do X e nota rápida. No desktop use F8 para esse menu, F9 ou Ctrl+Alt+S para salvar a aba, F7 para tradução e F10 para o chat opcional. A transcrição rápida fica em F8 → 5. Esc cancela o menu. Veja [fluxos, curadoria e limites](docs/CAPTURA.md).

## Privacidade e integrações

- O perfil, a porta e o registro nativo são próprios desta edição. Para outro perfil vazio defina `BRAIN_SCRAP_COMMUNITY_DIR` antes de iniciar. Não aponte para uma instalação anterior. O perfil guarda configurações, histórico e registros locais. Rascunhos podem permanecer no armazenamento do navegador até envio ou descarte.
- A instalação inicial não conecta uma conta, não importa chaves genéricas do ambiente e não inclui pesos. Formatação, transcrição e análise automática começam vazias. A captura de URLs consulta a fonte e pode usar serviços públicos de terceiros. Para trabalhar sem rede, use arquivos de texto locais. Mantenha a API restrita à máquina local.
- Provedores são opcionais e podem cobrar. Em **Configurações**, escolha provedor e modelo e informe a chave apenas se quiser enviar conteúdo. As chaves salvas usam DPAPI. A integração por ambiente só lê nomes com prefixo `BRAIN_SCRAP_COMMUNITY_`. O Codex usa uma pasta de sessão própria no perfil. A análise de pensamentos, se ativada, pode processar itens pendentes e trechos relacionados. Deixe-a desativada se não quiser esse envio.
- Para áudio e vídeo, alguns fluxos requerem FFmpeg no PATH. Reuniões locais têm dependências opcionais em `.[meeting]` e precisam de modelos fornecidos separadamente. Para busca semântica local, veja `integrations/speciality-local-requirements.txt` e `scripts/prepare_speciality_encoder.py`. Esse script baixa pesos somente quando você o executa. Configure a pasta com `BRAIN_SCRAP_COMMUNITY_ENCODER_DIR`.
- Para usar a extensão, habilite o modo de desenvolvedor em Extensões do Edge ou Chrome e carregue a pasta `extension` sem compactação. Com o painel aberto, use o ícone ou Alt+Shift+S. Para recursos que verificam a origem, defina `BRAIN_SCRAP_COMMUNITY_EXTENSION_ID` com o identificador de 32 letras exibido pelo navegador antes de iniciar o app. Outra opção é executar **Install Extension Auto-Launch.bat** e informar esse ID para registrar também o início automático pelo navegador. Desfaça com `& $python -m brain_scrap.desktop.native_host --unregister`.
- Para o leitor do Obsidian, copie os dois arquivos de `integrations/obsidian/speciality-audition` para `.obsidian/plugins/brain-scrap-speciality-audition` no cofre escolhido e habilite o plugin. O leitor confere as revisões locais.
- **Install Explorer Context Menu.bat** integra o menu clássico. O menu moderno é opcional e requer compilador, SDK, elevação e confiança em certificado local. Consulte [compilação e testes](CONTRIBUTING.md) antes de instalar. O painel funciona sem esses registros.

## Distribuição

O código vem sem histórico, ambiente virtual, modelos ou dados de uso. O código próprio usa a [licença MIT](LICENSE). Veja [atribuições e recursos de terceiros](NOTICE.md) antes de redistribuir. [Contribuição, testes e build](CONTRIBUTING.md).

# Guia de captura

## Curadoria das notas do Obsidian

Nas capturas estruturadas de links e arquivos, o Brain-Scrap normaliza o título e compara a fonte com outros scraps estruturados dentro da pasta de destino. A comparação roda localmente. Arquivos pessoais sem os marcadores da captura, pacotes de referências web e pastas de anexos ficam de fora.

| Classificação | Como interpretar |
| --- | --- |
| Pista | Fonte curta, leitura parcial, lista possivelmente incompleta ou ausência de passagem pertinente. Confira o original. |
| Relato | Uma passagem literal da fonte trata da ideia. A classificação não comprova todas as afirmações do resumo. |
| Testado por mim | Em **Histórico → Registrar teste**, você informou o que aplicou e qual foi o resultado. Um resultado negativo também conta. O registro fica datado dentro da nota. |

Para procurar as notas no Obsidian, use `[confianca:Relato]`, `[confianca:Testado por mim]` ou `[sinal:Redundante]`. O sinal e a experiência pessoal são independentes.

- **Sinal** indica uma passagem de apoio sem repetição substancial detectada. **Possível ruído** pede revisão. **Redundante** indica texto igual ou pelo menos 80% dos grupos distintos de cinco palavras relevantes da nova fonte já encontrados em uma única outra nota. A mesma URL continua seguindo a deduplicação existente. Sem o original salvo, a comparação posterior depende do hash e dos metadados.
- A análise usa sobreposição de título, tags e termos da fonte. Ela pode perder paráfrases ou confundir temas próximos. Até três notas relacionadas recebem links por nome. Nomes ambíguos são evitados. O Obsidian gera os backlinks.
- Fontes com menos de 100 caracteres, menos de 12 palavras informativas distintas, somente o título ou chamadas curtas com link t.co não recebem uma síntese especulativa. Para listas com quantidade no título, a maior lista da síntese é comparada à quantidade anunciada. A contagem é um alerta, não uma verificação semântica item a item.
- Com organização e criação de pastas habilitadas e layout plano, ao chegar ao décimo scrap diretamente na pasta, o sistema abre uma subpasta pelo tema compartilhado, respeitando a profundidade configurada. Notas classificadas com o mesmo tema e registro de captura acompanham a mudança. Notas do Instagram ficam com os anexos. Os originais movidos são copiados para um ZIP em `.brain-scrap-backups` no cofre. A mudança atualiza o índice e o histórico.

## Traduzir seleção com o mouse ou F7

Se quiser sugestões, ative-as em Configurações. Com as sugestões ativas e o Brain-Scrap aberto na bandeja, arraste para selecionar texto ou dê dois cliques em uma palavra. Clique em **Traduzir** junto ao cursor ou use **F7** para traduzir diretamente. O botão desaparece em alguns segundos. Só selecionar texto não inicia uma chamada à OpenAI.

- A janela detecta o idioma e traduz para português do Brasil. Para texto em português, o destino automático é inglês. Mude qualquer seletor para traduzir novamente ou use **⇄** para inverter o sentido a partir do resultado. **Copiar** copia a tradução e **Esc** fecha a janela.
- A leitura depende da seleção exposta pelo aplicativo ao Windows UI Automation. Campos identificados como senha são ignorados. Se o aplicativo não expuser a seleção, use **F7**, cole até 5.000 caracteres e pressione **Ctrl + Enter**. O Brain-Scrap não grava traduções no histórico ou no Obsidian.
- Em **Configurações → Atalhos e área de trabalho**, altere o atalho, desative a sugestão ou escolha o provedor padrão. Deixe o atalho vazio para desativá-lo. Uma atribuição anterior de F7 tem prioridade.
- **OpenAI API** usa a chave já configurada em **Configurações** e o modelo `gpt-4o-mini`, com cobrança pela API. **ChatGPT** usa o [Codex CLI](https://developers.openai.com/codex/cli/) instalado e o modelo `gpt-6-luna`. Se precisar, selecione **ChatGPT** na janela e clique em **Entrar com ChatGPT** para concluir o [login no navegador](https://learn.chatgpt.com/docs/auth). Essa opção usa a sessão e os limites do Codex. Não há troca automática de provedor em caso de erro.

## Escolher captura com F8

Com uma página aberta no Brave ou em outro navegador compatível, pressione **F8**. A janela mostra o link da aba antes de iniciar qualquer download. Edite o endereço se necessário. Selecione com o mouse, use as setas e Enter ou pressione um número fora do campo de texto. Esc cancela.

| Tecla | Ação | Resultado |
| --- | --- | --- |
| 1 ou Enter | Markdown + design | Uma única renderização gera a nota completa, a prévia e o ZIP. |
| 2 | Página em Markdown | Converte o corpo inteiro do HTML renderizado, incluindo navegação, tabelas, links, blocos de código e rodapé, sem resumo por IA. |
| 3 | Referência de design | Salva uma ficha com cores, famílias tipográficas, prévia JPEG e ZIP. |
| 4 | Captura automática | Mesmo fluxo de nota do F9, com os provedores configurados. |
| 5 | Transcrição rápida | Abre a consulta de legendas sem iniciar uma transcrição paga. |
| 6 | Post do X + fotos e comentários | Salva a publicação, as fotos originais e uma seleção de respostas em Markdown e ZIP. |
| 7 | Nota rápida | Salva um pensamento diretamente no cofre. |

**F9** continua direto, sem seletor. **F10** abre o chat opcional. O menu também fica em **Escolher captura** no [painel](http://127.0.0.1:18765/#capturar=), na bandeja e na extensão. Se o navegador já carregou a extensão, recarregue-a para ver o novo botão. O atalho da janela é configurável em **Configurações → Atalhos e área de trabalho**. Uma atribuição anterior de F8 à captura automática tem prioridade.

### Post do X com fotos e comentários

Abra uma publicação pública em x.com ou twitter.com, pressione **F8** e escolha **6**. Links de foto como `/photo/2` capturam a publicação inteira. A nota e as fotos ficam em **Obsidian → pasta de destino → Referências web**. No histórico, use **Baixar post e fotos .zip** e extraia o pacote para abrir `post.md` com as imagens locais.

- O modo usa a fonte pública do X via FxTwitter quando o fallback está habilitado. Baixa até quatro fotos da publicação principal em resolução original, com limite de 12 MiB e 40 milhões de pixels por imagem. Vídeos e anexos das respostas ficam fora do pacote.
- Com Apify ativo e chave configurada, a opção 6 consulta `apidojo/twitter-replies-scraper` para até 100 itens. Em conversas com pelo menos 50 respostas e poucos participantes na amostra, o ator padrão `apidojo/tweet-scraper` pode buscar até 50 itens adicionais por relevância. Se a fonte pública falhar, essa segunda consulta é reservada à publicação principal. O aplicativo solicita ao Apify limites de US$ 0,06 e US$ 0,02 por execução, respectivamente. O plano pode restringir a quantidade retornada. Sem Apify, a publicação pública e as fotos ainda podem ser salvas.
- A nota separa a sequência do autor e prioriza até dez comentários de terceiros, com as respostas do autor disponíveis. A seleção local usa vínculo com a conversa, perguntas, curtidas e tamanho do texto. Mantém um link para cada item e avisa quando o contador indica cobertura parcial. Não envia o material à OpenAI.

### Onde encontrar a referência

As três primeiras opções salvam em **Obsidian → pasta de destino → Referências web**, mesmo se houver outro provedor de notas automáticas. Cada captura explícita concluída ganha uma pasta própria. Solicitações simultâneas da mesma URL e do mesmo modo são agrupadas. As referências ficam fora da deduplicação e da lista de categorias do F9.

- A nota contém a fonte e a data. No histórico, **Baixar nota .md** e **Baixar site .zip** dão acesso aos arquivos salvos, sem novo download da página.
- Para consultar a referência local, extraia o ZIP e abra **index.html**. Ele contém o HTML estático com caminhos reescritos para **assets/**, o inventário **manifest.json**, a prévia quando disponível e **pagina.md** no modo combinado. Os scripts externos carregados ficam como **.js.txt** para consulta. Não há execução de scripts nem envio de formulários na cópia.
- O seletor trabalha com a página do link, sem percorrer o restante do domínio. O [Playwright](https://playwright.dev/python/docs/screenshots) abre uma sessão limpa no Edge ou Chromium, sem os cookies do Brave, e o [markdownify](https://pypi.org/project/markdownify/) converte o HTML. As opções 1 a 3 não enviam o conteúdo à OpenAI ou ao Apify. A nota pode conter links de imagens externas da fonte.
- O download adapta o Website-Downloader do projeto Design System, incluindo rolagem para carregamento progressivo, nomes de arquivos por hash e conversão de referências CSS. Usa a página pública de desktop de 1.440 px de largura. Login, conteúdo em iframes, vídeos, telas infinitas, recursos não carregados e interações dependentes de servidor podem ficar de fora. Cores e fontes refletem os estilos calculados de até 6.000 elementos.
- O navegador carrega URLs públicas HTTP/HTTPS nas portas padrão. Há limites de 95 segundos, 320 requisições, 12 MiB por recurso, 96 MiB no total, 16 milhões de caracteres de HTML e 30.000 px de rolagem e prévia. Confira os avisos da nota e do histórico em capturas parciais.

No ambiente virtual, instale o projeto com `python -m pip install -e .`. Em máquinas sem Edge, use `python -m playwright install chromium`. Para incluir os testes de interface no Windows com Edge, defina `$env:BRAIN_TEST_DESKTOP='1'` e execute `python -m pytest`.

A API local aceita `POST /api/capture-page` com `{"url":"https://example.org/","mode":"both"}` (ou `markdown`, `design`). Consulte `GET /api/jobs` e baixe a nota ou o ZIP com `GET /api/jobs/{id}/page/markdown` ou `GET /api/jobs/{id}/page/zip`.

## Transcrição rápida

Com o Brain-Scrap aberto, use **F8 → 5** na aba de um vídeo ou abra [Transcrição rápida](http://127.0.0.1:18765/transcricao). Um atalho próprio pode ser configurado em **Configurações → Atalhos e área de trabalho**. Deixe o campo vazio para desativá-lo.

1. **Buscar transcrição** procura um texto já salvo pelo Brain-Scrap no Obsidian. A nota precisa estar no cofre atual, corresponder ao vídeo e conter a seção de texto original e um registro de transcrição no histórico. Para YouTube, a busca também tenta as legendas públicas se necessário. Sem envio a um modelo de IA e sem uso do Apify.
2. **Transcrever áudio** solicita uma nova transcrição pelo provedor configurado. Aceita YouTube, inclusive Shorts, e Reels públicos do Instagram. A disponibilidade depende do acesso ao vídeo. O Gemini pode receber diretamente o link do YouTube. Quando necessário, o aplicativo usa yt-dlp e FFmpeg para obter e dividir o áudio. Provedores remotos podem cobrar pelo uso.
3. Em **Arquivo**, selecione ou arraste um vídeo ou áudio de até 1 GiB e clique em **Transcrever áudio**. Legendas SRT e VTT de até 5 MiB são lidas automaticamente no computador. A cópia temporária é removida ao terminar.
4. Use **Copiar texto** ou **Baixar TXT** antes de sair. A transcrição rápida não cria uma nota nem uma entrada no histórico de capturas. Mantenha a página aberta durante o processamento. Fechar a aba pode não cancelar uma requisição já enviada ao provedor.

O painel, a bandeja do Windows e o popup da extensão também oferecem **Transcrição rápida**. Recarregue a extensão se ela já estava instalada. Para vídeos do histórico, use **Ver transcrição**.

## Captura completa com F9

**F9** e **Ctrl+Alt+S** mantêm o fluxo de gravação de notas. Para copiar a fala original de uma captura com transcrição, use **Copiar transcrição** no aviso de conclusão do Windows ou no histórico do painel ou da extensão. O aviso fica disponível por 20 segundos se as notificações estiverem habilitadas. A cópia ocorre apenas ao clicar.

O botão lê o texto da nota específica, sem nova chamada a modelos. São necessários um registro de transcrição, a nota ainda presente no cofre configurado e a seção recolhível de conteúdo original. A API local oferece o mesmo texto em `GET /api/jobs/{job_id}/transcript`. Se o texto não estiver disponível, use F8 → 5 para buscar outra vez.

### Exemplos opcionais de configuração OpenAI

A disponibilidade dos identificadores sugeridos pelo aplicativo depende do provedor e da conta. Nenhum modelo vem ativado.

- **GPT-Transcribe** recebe o áudio já extraído em partes. Em F9 o modo `captions_first` usa legendas antes do áudio. Na transcrição rápida, a conversão de áudio requer um clique próprio.
- **GPT-6 Luna** edita material curto, de até 1.600 caracteres, em uma única chamada. Para material maior ele classifica o tipo de nota e a pasta a partir de uma amostra de até 3.600 caracteres. É possível desativar essa etapa limpando o campo do decisor.
- **GPT-6.1 Terra** organiza material longo em resumo, tópicos e ações. Se o decisor ficar indisponível, o editor pode seguir sozinho. Se a edição falhar, a nota sinaliza a captura local.
- O aplicativo monta o Markdown e valida citações, títulos e seções. Para conteúdo acima do limite configurado, a síntese parcial considera trechos do início, meio e fim. A seção original preserva o conteúdo capturado quando habilitada.

O limite padrão da edição é 120.000 caracteres. As escolhas de provedor, editor e decisor ficam em **Configurações**. O fluxo do Google Meet usa configurações próprias. Notas anteriores continuam intactas.

### Entradas para salvar notas

| Entrada | Comportamento |
| --- | --- |
| F9 ou Ctrl+Alt+S | Captura a URL do navegador em primeiro plano. |
| Extensão Chromium | Captura a página, o texto visível ou um link. Alt+Shift+S é o atalho sugerido da extensão. O Google Meet tem um fluxo próprio de gravação e revisão. |
| Painel e bandeja | Permitem capturar um link ou a aba ativa conforme a ação escolhida. |
| Explorer | **Enviar para Segundo Cérebro** processa o arquivo selecionado quando o menu está instalado. |
| CLI | `python -m brain_scrap capture <url>` e `python -m brain_scrap send-file <caminho>` usam o fluxo de notas. |
| API local | `POST /api/capture`, `/api/capture/active`, `/api/capture-file` e `/api/capture-visible-page` enviam capturas. Consulte `GET /api/jobs` e `GET /api/health`. |

O painel mostra as 50 capturas mais recentes. Registros antigos com origem `hotkey` podem ter vindo da bandeja ou da API de aba ativa. Novos registros distinguem essas ações e incluem `trigger_key` quando um atalho global iniciou a captura. A extensão usa `extension` para várias ações.

### API de transcrição

O servidor escuta em `127.0.0.1:18765` por padrão. Em [Swagger](http://127.0.0.1:18765/docs), consulte os endpoints ou envie diretamente as requisições. A resposta contém `text`, `source` e `provider_used`.

- `POST /api/transcript` recebe JSON com `url` e `mode`. O padrão `quick` procura a nota e depois as legendas. `captions` consulta somente as legendas públicas do YouTube. `audio` aciona explicitamente o provedor de transcrição.
- `POST /api/transcript/file?extension=srt` recebe os bytes do arquivo no corpo da requisição. Para enviar mídia, use, por exemplo, `?extension=mp4&mode=audio`. São aceitos MP3, MP4, M4A, WAV, OGG, WebM, MKV, MOV, FLAC e AAC.


## Other second brains

Implement `BrainStorage` in `brain_scrap.storage.base`: supply `storage_id`, `display_name`, `save_note(draft, markdown, idempotency_key)`, `health_check()`, and `get_capabilities()`. Return a `StorageReceipt` from `save_note`; preserve idempotency for repeat captures. Register the adapter in a `StorageRegistry` and pass it to `CapturePipeline(storage_registry=...)`, then select its `storage_id` in settings. The existing Obsidian, JSON-folder and webhook adapters provide examples.

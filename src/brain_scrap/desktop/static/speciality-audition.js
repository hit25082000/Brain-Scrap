const byId = id => document.getElementById(id);
const statusText = byId('status');
const endpoint = '/api/speciality-audition';
let session;
let settings;
let reviewCursor = 0;
let cycleId;
let scannedNotes = 0;
let renderedSuggestions;

function element(parent, name, text) {
  const child = document.createElement(name);
  if (text) child.textContent = text;
  parent.append(child);
  return child;
}

async function request(path = '', method = 'GET', body) {
  const options = { method };
  if (body) {
    options.headers = { 'Content-Type': 'application/json', 'X-Speciality-Session': session };
    options.body = JSON.stringify(body);
  }
  const response = await fetch(endpoint + path, options);
  const data = await response.json();
  if (!response.ok) throw Error(data.message || data.detail?.message || 'Confira os campos e tente novamente.');
  return data;
}

function obsidianLink(parent, label, uri, bookId, pageOffset = 0, item) {
  if (!uri?.startsWith('obsidian://open?')) return;
  const link = element(parent, 'a', label);
  link.href = uri;
  const check = async event => {
    event.preventDefault();
    try {
      const path = '/library/' + encodeURIComponent(bookId) + (pageOffset ? '?offset=' + pageOffset : '');
      const fresh = await request(path);
      const current = item ? fresh.items.find(value => value.id === item.id &&
        value.path === item.path && value.revision === item.revision)?.uri : fresh.uri;
      if (link.isConnected && currentBook === bookId && current === uri) {
        window.location.assign(current);
        return;
      }
    } catch (error) {
      statusText.textContent = error.message;
    }
    if (currentBook === bookId) await openBook(bookId, returnFocus, { background: true });
  };
  link.addEventListener('click', check);
  link.addEventListener('auxclick', check);
  link.addEventListener('contextmenu', event => event.preventDefault());
  link.addEventListener('dragstart', event => event.preventDefault());
}

function editingReview() {
  return document.activeElement?.closest('form, #topics, #proposals, #cleanup, #review-list, dialog');
}

async function refresh({ background = false } = {}) {
  const data = await request('?summaries=true&cursor=' + reviewCursor);
  if (background && editingReview() && !['queued', 'processing'].includes(data.cycle?.state)) return;
  reviewCursor = data.cursor;
  byId('previous-review').disabled = reviewCursor === 0;
  byId('next-review').disabled = reviewCursor + 25 >= data.review_total;
  byId('review-pagination').hidden = data.review_total <= 25;
  byId('review-page').textContent = data.review_total ?
    'Página ' + (Math.floor(reviewCursor / 25) + 1) + ' de ' + Math.ceil(data.review_total / 25) : '';
  session = data.session;
  if (!settings || settings.revision !== data.settings.revision) {
    for (const name of ['includes', 'excludes']) byId(name).value = data.settings[name].join('\n');
    fillRules(data);
    byId('inspect-links').checked = data.settings.inspect_links;
    if (data.fixture) {
      byId('configuration').open = !data.settings.includes.length;
      if (!data.settings.includes.length) byId('curation').open = true;
    }
  }
  settings = data.settings;
  const review = data.cycle;
  cycleId = review?.id;
  scannedNotes = review?.scanned || 0;
  const states = { queued: 'Na fila', processing: 'Em análise', ready: 'Revisão pronta',
    blocked: 'Revisão pendente', partial: 'Revisão parcial', paused: 'Rotina pausada',
    stale: 'Regras atualizadas. Use Analisar agora para conferir as fontes.' };
  statusText.textContent = !settings.includes.length ? 'Configure as pastas para começar' :
    (states[review?.state] || 'Primeira revisão pendente');
  byId('fixture').hidden = !data.fixture;
  updateSummary(data);
  const running = ['queued', 'processing'].includes(review?.state);
  byId('discover-books').disabled = !settings.includes.length || running;
  if (discoveryRequested) {
    byId('discovery-progress').hidden = false;
    if (!solRunning && running) {
      const coverage = review.scanned ? (review.processed || 0) + ' / ' + review.scanned + ' notas neste ciclo' : 'Inventariando pastas';
      byId('discovery-status').textContent = coverage + (review.remaining ? ' · ' + review.remaining + ' pendentes' : '');
    } else if (!solRunning) {
      byId('discovery-status').textContent = discoveryMessage ||
        'Busca local ' + data.local_search + ' · ' + (review?.scanned || 0) + ' notas inventariadas';
    }
    byId('discover-sol').hidden = data.semantic_mode === 'off' || running || !review || review.state === 'paused';
    byId('discover-sol').disabled = solRunning;
  }
  byId('run').disabled = !settings.includes.length || running;
  byId('stop').hidden = !settings.includes.length || review?.state === 'paused' ||
    (!data.fixture && !settings.enabled && !running);
  byId('resume').hidden = review?.state !== 'paused';
  byId('resume').disabled = !settings.includes.length;
  byId('vault').textContent = data.fixture ? 'Cofre descartável desta prévia' : data.vault;
  byId('viewer').textContent = data.viewer ? 'Visor configurado no Obsidian.' :
    'Ativar visor local: instale e habilite Brain-Scrap Speciality Audition no Obsidian.';
  byId('next-run').textContent = settings.enabled ? 'Próxima análise em ' +
    new Date(data.next_run).toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' }) : 'Análise manual';
  const cycle = byId('cycle');
  cycle.replaceChildren();
  if (review?.scanned !== undefined) {
    const metrics = element(cycle, 'dl');
    const metric = (label, value, description) => {
      const tile = element(metrics, 'div');
      element(tile, 'dt', label);
      element(tile, 'dd', String(value));
      if (description) element(tile, 'dd', description).className = 'metric-description';
    };
    metric('Notas verificadas', review.scanned, review.processed + ' tiveram o conteúdo lido novamente');
    metric('Problemas de leitura', (review.issues || []).length,
      review.remaining ? review.remaining + ' notas aguardam lote' : 'ocorrências da revisão');
    if (review.changed !== undefined) metric('Alterações nas fontes', review.changed,
      'notas novas ou alteradas · ' + review.removed + ' saíram do inventário');
    if (data.fixture && review.covered_weeks?.length) {
      const weeks = review.covered_weeks.map(week => new Date(week + 'T12:00:00').toLocaleDateString('pt-BR'));
      element(cycle, 'p', 'Semanas de referência: ' + weeks.join(', '));
    }
    if (review.updated?.length) element(cycle, 'p', 'Referências atualizadas: ' + review.updated.join(', '));
    if (review.issues?.length) {
      const list = element(cycle, 'ul');
      for (const issue of review.issues) element(list, 'li', [issue.path, issue.reason].filter(Boolean).join(' · '));
    }
  } else {
    element(cycle, 'p', review ? 'As contagens ficam disponíveis após o inventário das notas.' :
      'O resumo aparece após a primeira execução.');
  }
  renderSuggestions(data);
  const cleanup = byId('cleanup');
  cleanup.replaceChildren();
  renderCleanup(cleanup, data);
}

function renderSuggestions(data) {
  const proposals = byId('proposals');
  const subjects = data.proposals.filter(proposal => proposal.kind !== 'cleanup');
  const message = data.suggestion_message || 'Há sugestões em outras páginas da revisão.';
  const signature = JSON.stringify([subjects, message]);
  if (renderedSuggestions === signature) return;
  renderedSuggestions = signature;
  const expanded = new Set([...proposals.querySelectorAll('[aria-expanded="true"]')]
    .map(button => button.getAttribute('aria-controls')));
  proposals.replaceChildren();
  if (!subjects.length) element(proposals, 'p', message);
  for (const proposal of subjects) {
    const card = element(proposals, 'article');
    card.className = 'suggestion-card';
    element(card, 'h3', (proposal.kind === 'split' ? 'Dividir ' : 'Criar ') + proposal.name);
    const actions = element(card, 'div');
    actions.className = 'actions';
    const view = element(actions, 'button');
    const detail = element(card, 'div');
    detail.id = 'suggestion-' + proposal.id;
    view.setAttribute('aria-controls', detail.id);
    let accept;
    const setExpanded = open => {
      detail.hidden = !open;
      view.setAttribute('aria-expanded', String(open));
      view.textContent = open ? 'Recolher' : 'Visualizar';
      if (accept) accept.disabled = !open;
    };
    setExpanded(expanded.has(detail.id));
    view.addEventListener('click', () => setExpanded(detail.hidden));
    element(detail, 'h4', 'Por que foi sugerida?');
    element(detail, 'p', proposal.reason);
    element(detail, 'h4', 'Subtópicos');
    if (proposal.kind === 'split') {
      const plan = element(detail, 'ul');
      for (const group of proposal.groups) {
        element(plan, 'li', group.heading + ' · ' + group.items.length + ' itens, ' + group.sources + ' fontes');
      }
      element(detail, 'p', proposal.remaining + ' itens gerais permanecem na nota principal.');
    } else {
      element(detail, 'p', proposal.sources + ' fontes · ' + proposal.headings.join(', '));
    }
    element(detail, 'h4', 'Fontes e evidências');
    const examples = element(detail, 'ul');
    const items = proposal.kind === 'split' ? proposal.groups.map(group => group.items[0]) : proposal.examples;
    for (const item of items) element(examples, 'li', (item.quote || item.text) + ' · ' + item.path + ':' + item.line);
    for (const [decision, label] of [['accept', 'Aceitar'], ['dismiss', 'Dispensar']]) {
      const button = element(actions, 'button', label);
      if (decision === 'accept') {
        accept = button;
        accept.disabled = detail.hidden;
      }
      button.addEventListener('click', () => void action(async () => {
        await request('/decisions', 'POST', {
          id: crypto.randomUUID(), action: decision, target: proposal.id, fingerprint: proposal.fingerprint
        });
        await refresh();
      }));
    }
  }
}

function renderCleanup(cleanup, data) {
  const candidates = data.proposals.filter(proposal => proposal.kind === 'cleanup');
  if (!candidates.length && !data.moves.length) element(cleanup, 'p', 'Nenhuma nota em revisão.');
  for (const operation of [...data.moves, ...candidates]) {
    const card = element(cleanup, 'article');
    element(card, 'h3', operation.name);
    element(card, 'p', operation.reason);
    element(card, 'p', 'Original: ' + operation.path);
    if (operation.alternative) element(card, 'p', 'Alternativa: ' + operation.alternative);
    if (operation.state) element(card, 'p', ({
      prepared: 'Mova no Obsidian para ' + operation.destination,
      archived: 'Arquivado e verificado neste dispositivo',
      restoring: 'No Obsidian, retorne a nota a ' + operation.path,
      restored: 'Restaurado e verificado neste dispositivo',
      conflict: 'Conflito. Confira os vínculos e a origem antes de continuar.'
    })[operation.state]);
    for (const issue of operation.issues || []) element(card, 'p', issue);
    if (operation.protected) element(card, 'p', 'Revisar — fonte protegida');
    for (const item of operation.unique || []) element(card, 'p', item.quote);
    const buttons = ({
      prepared: [['verify', 'Verificar arquivamento']],
      archived: [['restore', 'Restaurar']],
      restoring: [['verify_restore', 'Verificar restauração']],
      conflict: [['verify', 'Verificar arquivamento'], ['restore', 'Restaurar'], ['verify_restore', 'Verificar restauração']],
      restored: []
    })[operation.state] || [
      ['keep', 'Manter'],
      ...(operation.eligible ? [['prepare', 'Preparar arquivamento']] : [])
    ];
    const actions = element(card, 'div');
    actions.className = 'actions';
    for (const [choice, label] of buttons) {
      const button = element(actions, 'button', label);
      button.addEventListener('click', () => void action(async () => {
        if (choice === 'prepare' &&
            !window.confirm('Confirmar orientação individual para mover no Obsidian: ' + operation.destination + '?')) return;
        await request('/decisions', 'POST', { id: crypto.randomUUID(), action: choice, target: operation.id });
        await refresh();
      }));
    }
  }
}

async function action(task) {
  try {
    await task();
  } catch (error) {
    statusText.textContent = error.message;
  }
}

const lines = value => value.split('\n').map(line => line.trim()).filter(Boolean);
document.querySelector('a[href="#configuration"]').addEventListener('click', event => {
  if (!previewMode) {
    event.preventDefault();
    showPanel('rules');
    return;
  }
  if (!byId('reader').hidden) byId('reader-back').click();
  byId('curation').open = true;
  byId('configuration').open = true;
});
if (location.hash === '#proposals') byId('curation').open = true;
byId('settings').addEventListener('submit', event => {
  event.preventDefault();
  const save = event.submitter;
  const feedback = byId('rules-status');
  save.disabled = true;
  feedback.textContent = '';
  void (async () => {
    const saved = await request('/settings', 'PUT', { ...settings, ...readRules(),
      inspect_links: byId('inspect-links').checked, includes: lines(byId('includes').value),
      excludes: lines(byId('excludes').value) });
    const changedScope = ['includes', 'excludes'].some(k => JSON.stringify(settings[k]) !== JSON.stringify(saved[k]));
    if (!previewMode && saved.includes.length && changedScope) {
      await request('/runs', 'POST', { id: crypto.randomUUID(), action: 'run' });
    }
    await refresh();
    await updateLibrary({ reset: true });
    feedback.textContent = 'Configuração salva.';
    if (!previewMode && changedScope && saved.includes.length) showPanel('shelf');
  })().catch(error => { feedback.textContent = error.message; }).finally(() => { save.disabled = false; });
});
setupLibrary();
void action(refresh);
byId('previous-review').addEventListener('click', () => {
  reviewCursor = Math.max(0, reviewCursor - 25);
  void action(refresh);
});
byId('next-review').addEventListener('click', () => {
  reviewCursor += 25;
  void action(refresh);
});
for (const id of ['run', 'analyze', 'stop', 'resume']) {
  const name = id === 'analyze' ? 'run' : id;
  byId(id).addEventListener('click', () => void action(async () => {
    await request('/runs', 'POST', { id: crypto.randomUUID(), action: name,
      target: name === 'run' ? undefined : cycleId });
    await refresh();
  }));
}
setInterval(() => {
  if (!editingReview() || byId('analyze').disabled) refresh({ background: true }).catch(() => {});
}, 4000);
let pages = [''];
let nextPage;
let currentBook;
let returnFocus;
let libraryRequest = 0;
let bookRequest = 0;
let librarySignature = '';
let readerSignature = '';

async function updateLibrary({ reset = false } = {}) {
  if (reset) pages = [''];
  const pending = ++libraryRequest;
  const params = new URLSearchParams({ query: byId('library-query').value, cursor: pages.at(-1) });
  let data;
  try {
    data = await request('/library?' + params);
  } catch (error) {
    if (pending !== libraryRequest) return;
    if (pages.length > 1) return updateLibrary({ reset: true });
    byId('topics').replaceChildren();
    byId('library-count').textContent = error.message;
    throw error;
  }
  if (pending !== libraryRequest) return;
  session = data.session;
  nextPage = data.next_cursor;
  const signature = JSON.stringify([pages.length, data.books, data.total, nextPage]);
  if (signature === librarySignature) return;
  librarySignature = signature;
  byId('library-count').textContent = data.total
    ? data.total + (data.total === 1 ? ' livro' : ' livros')
    : (params.get('query') ? 'Nenhum livro corresponde à busca.' : 'A estante está vazia.');
  byId('library-pages').hidden = pages.length === 1 && !nextPage;
  byId('library-prev').disabled = pages.length === 1;
  byId('library-next').disabled = !nextPage;
  const shelf = byId('topics');
  const focus = document.activeElement?.dataset.book;
  shelf.replaceChildren();
  for (const book of data.books) {
    const cover = element(shelf, 'button');
    cover.className = 'book-cover';
    cover.dataset.book = book.id;
    cover.dataset.palette = String([...book.id].reduce((sum, letter) => sum + letter.charCodeAt(0), 0) % 5);
    const words = book.name.split('/');
    const title = element(cover, 'span');
    if (words.length > 1) element(title, 'span', words.slice(0, -1).join(' / ')).className = 'cover-parent';
    element(title, 'span', words.at(-1)).className = 'cover-title';
    if (book.state === 'review') element(cover, 'span', 'Para revisar').className = 'cover-state';
    if (book.state === 'category') {
      const facts = element(cover, 'span', count(book.notes, 'nota'));
      facts.className = 'cover-state';
      if (book.repeated) element(facts, 'span', count(book.repeated, 'repetição', 'repetições'));
      if (book.removed) element(facts, 'span', count(book.removed, 'removida', 'removidas'));
    }
    cover.addEventListener('click', () => void action(() => openBook(book.id, cover)));
    if (focus === book.id) cover.focus();
  }
}

function renderEvidence(container, item, bookId, pageOffset = 0) {
  const entry = element(container, 'li');
  element(entry, 'p', item.quote || item.text);
  const source = element(entry, 'div');
  source.className = 'source-meta';
  obsidianLink(source, item.path?.split('/').at(-1)?.replace(/\.md$/i, '') + ' · linha ' + item.line,
    item.uri, bookId, pageOffset, item);
  if (item.state !== 'ready') element(source, 'span', (item.path || '') + ' · Fonte alterada ou indisponível');
  if (item.repeated_in?.length) {
    const details = element(entry, 'details');
    element(details, 'summary', count(item.repeated_in.length, 'outra ocorrência', 'outras ocorrências'));
    for (const other of item.repeated_in) {
      const note = element(details, 'button', other.title + ' · linha ' + other.line);
      note.addEventListener('click', () => void readSource(other));
    }
  }
  if (previewMode && item.revision) element(source, 'span', ' · versão ' + item.revision.slice(0, 8));
}

async function openBook(id, focus = returnFocus, { background = false } = {}) {
  const pending = ++bookRequest;
  returnFocus = focus;
  let book;
  try {
    book = await request('/library/' + encodeURIComponent(id));
  } catch (error) {
    if (background && id === currentBook) {
      byId('book-content').replaceChildren();
      readerSignature = '';
      element(byId('book-content'), 'p', error.message);
      return;
    }
    throw error;
  }
  if (pending !== bookRequest) return;
  const signature = JSON.stringify(book);
  if (background && signature === readerSignature) return;
  readerSignature = signature;
  currentBook = id;
  byId('overview').hidden = true;
  byId('shelf').hidden = true;
  byId('reader').hidden = false;
  byId('curation').hidden = true;
  const content = byId('book-content');
  content.replaceChildren();
  const title = element(content, 'h2', book.name);
  title.tabIndex = -1;
  if (!background) title.focus();
  if (book.category) {
    renderCategory(content, book);
    return;
  }
  const meta = element(content, 'div');
  meta.className = 'actions';
  if (book.state === 'review') element(meta, 'span', 'Para revisar').className = 'reader-state';
  if (book.state === 'conflict') element(meta, 'span', 'Referência em conflito');
  if (book.state === 'pending') element(meta, 'span', 'Busca incompleta');
  if (book.provider === 'gpt-6.2-sol') element(meta, 'span', 'Com análise de Sol').className = 'reader-state';
  obsidianLink(meta, 'Abrir no Obsidian', book.uri, id);
  if (book.state === 'review') {
    const explanation = element(content, 'div');
    explanation.className = 'book-explanation';
    content.insertBefore(explanation, meta);
    element(explanation, 'h3', 'Por que foi sugerido?');
    element(explanation, 'p', book.reason);
    element(explanation, 'h3', 'Subtópicos');
    const list = element(explanation, 'ul');
    for (const name of book.subtopics) element(list, 'li', name);
  }
  if (book.state === 'review') {
    for (const [operation, label] of [['accept', 'Aceitar e salvar'], ['dismiss', 'Dispensar']]) {
      const decide = element(meta, 'button', label);
      decide.addEventListener('click', () => void action(async () => {
        decide.disabled = true;
        try {
          const result = await request('/decisions', 'POST', {
            id: crypto.randomUUID(), action: operation, target: book.id, fingerprint: book.fingerprint
          });
          if (operation === 'accept') await openBook(result.id || book.id);
          else byId('reader-back').click();
          await updateLibrary({ reset: true });
        } finally {
          decide.disabled = false;
        }
      }));
    }
  }
  const sources = element(meta, 'button', 'Revisar fontes');
  const sourceEditor = element(content, 'div');
  sourceEditor.className = 'source-editor';
  sourceEditor.hidden = true;
  sources.setAttribute('aria-expanded', 'false');
  sources.addEventListener('click', () => void action(async () => {
    sourceEditor.hidden = !sourceEditor.hidden;
    sources.setAttribute('aria-expanded', String(!sourceEditor.hidden));
    if (!sourceEditor.hidden) await reviewSources(sourceEditor, book.id);
  }));
  if (book.correction_pending) element(content, 'p', book.correction_pending + ' correções aguardam conferência.');
  if (!book.items.length) element(content, 'p', 'Sem fontes confirmadas');
  else {
    element(content, 'h3', 'Destaques');
    const highlights = element(content, 'ol');
    highlights.className = 'reading-list';
    for (const item of book.items.slice(0, 12)) renderEvidence(highlights, item, id);
    if (book.total > 12) {
      const details = element(content, 'details');
      element(details, 'summary', 'Demais referências');
      const list = element(details, 'ol');
      list.className = 'reading-list';
      for (const item of book.items.slice(12)) renderEvidence(list, item, id);
      const more = element(details, 'button', 'Carregar mais fontes');
      let offset = book.next_offset;
      more.hidden = offset === null;
      more.addEventListener('click', () => void action(async () => {
        const next = await request('/library/' + encodeURIComponent(id) + '?offset=' + offset);
        if (pending !== bookRequest && currentBook !== id || !list.isConnected) return;
        for (const item of next.items) renderEvidence(list, item, id, offset);
        offset = next.next_offset;
        more.hidden = offset === null;
      }));
    }
  }
  if (book.connections?.length) {
    element(content, 'h3', 'Conexões');
    const connections = element(content, 'ul');
    connections.className = 'reading-list';
    for (const edge of book.connections) {
      const entry = element(connections, 'li');
      if (edge.id) {
        const connected = element(entry, 'button', edge.name);
        connected.addEventListener('click', () => void action(() => openBook(edge.id)));
      } else element(entry, 'strong', edge.name);
      element(entry, 'p', edge.reason);
      if (edge.sources?.length) element(entry, 'p', edge.sources.map(path => path.split('/').at(-1)).join(' · ')).className = 'source-meta';
    }
  }
}

async function reviewSources(panel, bookId, initialQuery = '') {
  panel.replaceChildren();
  const form = element(panel, 'form');
  const label = element(form, 'label', 'Localizar nota no cofre');
  const input = element(label, 'input');
  input.type = 'search';
  input.maxLength = 150;
  input.value = initialQuery;
  const submit = element(form, 'button', 'Buscar fontes');
  const message = element(panel, 'p');
  message.setAttribute('role', 'status');
  const list = element(panel, 'ul');
  list.className = 'reading-list';
  async function search() {
    submit.disabled = true;
    try {
      const data = await request('/library/' + encodeURIComponent(bookId) + '/sources?' +
        new URLSearchParams({ query: input.value }));
      if (!panel.isConnected) return;
      message.textContent = data.incomplete ? 'Parte do inventário está pendente. Descubra mais notas e tente de novo.' :
        data.sources.length ? '' : 'Nenhuma fonte elegível encontrada.';
      list.replaceChildren();
      for (const source of data.sources) {
        const row = element(list, 'li');
        element(row, 'strong', source.name);
        element(row, 'p', source.path).className = 'source-meta';
        if (source.excerpt) element(row, 'p', source.excerpt);
        if (source.choice || source.associated) element(row, 'p', source.choice === 'exclude' ?
          'Excluída manualmente' : source.choice === 'include' ? 'Incluída manualmente' : 'Associada');
        const buttons = element(row, 'div');
        buttons.className = 'actions';
        for (const [choice, label] of [['include', 'Incluir'], ['exclude', 'Excluir vínculo'], ['auto', 'Voltar ao automático']]) {
          if (choice === source.choice || (choice === 'auto' && !source.choice)) continue;
          const button = element(buttons, 'button', label);
          button.type = 'button';
          button.addEventListener('click', async () => {
            button.disabled = true;
            try {
              await request('/decisions', 'POST', {
                id: crypto.randomUUID(), action: 'correct', target: bookId, source: source.path,
                source_revision: source.revision, fingerprint: data.fingerprint, choice
              });
              await openBook(bookId, returnFocus);
              const updated = byId('book-content').querySelector('.source-editor');
              updated.hidden = false;
              byId('book-content').querySelector('[aria-expanded]').setAttribute('aria-expanded', 'true');
              await reviewSources(updated, bookId, input.value);
              updated.querySelector('[role="status"]').textContent = 'Correção salva neste cofre.';
            } catch (error) {
              message.textContent = error.message;
            } finally {
              button.disabled = false;
            }
          });
        }
      }
    } finally {
      submit.disabled = false;
    }
  }
  form.addEventListener('submit', event => {
    event.preventDefault();
    void action(search);
  });
  await search();
  input.focus();
}

byId('reader-back').addEventListener('click', () => {
  bookRequest++;
  currentBook = undefined;
  readerSignature = '';
  byId('book-content').replaceChildren();
  byId('reader').hidden = true;
  byId('shelf').hidden = false;
  byId('curation').hidden = !previewMode;
  byId('overview').hidden = previewMode;
  if (returnFocus?.isConnected) returnFocus.focus();
  else byId('library-query').focus();
  void action(updateLibrary);
});

byId('library-query').addEventListener('input', () => void action(() => updateLibrary({ reset: true })));
let discoveryRequested = false;
let discoveryMessage = '';
let solRunning = false;
byId('discover-books').addEventListener('click', () => void action(async () => {
  discoveryRequested = true;
  discoveryMessage = '';
  byId('discovery-progress').hidden = false;
  byId('discovery-status').textContent = 'Preparando a busca local…';
  await request('/runs', 'POST', { id: crypto.randomUUID(), action: 'discover' });
  await refresh();
}));
byId('discover-sol').addEventListener('click', async () => {
  const display = byId('discovery-status');
  try {
    const authorization = crypto.randomUUID();
    const batch = await request('/decisions', 'POST', { id: authorization, action: 'preview_discovery' });
    const coverage = batch.coverage;
    const totals = coverage.checked_passages + ' / ' + coverage.passages + ' passagens avaliadas, ' +
      coverage.checked_sources + ' / ' + coverage.sources + ' fontes cobertas';
    if (!batch.items) {
      display.textContent = totals + '. Nenhum trecho novo disponível.';
      discoveryMessage = display.textContent;
      return;
    }
    byId('batch-mode').textContent = batch.model + ' · ' + totals + '. ' +
      (batch.mode === 'simulated' ? 'Simulação local.' : 'Descoberta de temas em trechos fictícios pela assinatura.');
    byId('batch-payload').textContent = batch.prompt;
    const dialog = byId('batch-dialog');
    dialog.returnValue = 'cancel';
    dialog.addEventListener('close', async () => {
      if (dialog.returnValue !== 'authorize') return;
      solRunning = true;
      display.textContent = 'Análise do lote em andamento…';
      byId('discover-sol').disabled = true;
      try {
        const result = await request('/decisions', 'POST', {
          id: authorization, action: 'authorize_discovery', fingerprint: batch.fingerprint
        });
        const after = await request('/decisions', 'POST', { id: crypto.randomUUID(), action: 'preview_discovery' });
        discoveryMessage = (result.mode === 'simulated' ? 'Simulação local' : 'Sol pela assinatura') + ' · ' +
          after.coverage.checked_passages + ' / ' + after.coverage.passages + ' passagens, ' +
          after.coverage.checked_sources + ' / ' + after.coverage.sources + ' fontes avaliadas.';
      } catch (error) {
        discoveryMessage = error.message + ' · ' + totals;
      } finally {
        solRunning = false;
        byId('discover-sol').disabled = false;
        display.textContent = discoveryMessage;
        await action(() => updateLibrary({ reset: true }));
      }
    }, { once: true });
    dialog.showModal();
  } catch (error) {
    discoveryMessage = error.message + ' · ' + scannedNotes + ' notas inventariadas localmente.';
    display.textContent = discoveryMessage;
  }
});
let creation;
byId('create-book').addEventListener('click', () => {
  byId('create-dialog').showModal();
  byId('create-title').focus();
});
byId('create-cancel').addEventListener('click', () => byId('create-dialog').close());
byId('create-form').addEventListener('submit', async event => {
  event.preventDefault();
  const title = byId('create-title').value.trim();
  const submit = event.submitter;
  byId('create-error').textContent = '';
  if (!creation || creation.name !== title) creation = { id: crypto.randomUUID(), action: 'create', name: title };
  submit.disabled = true;
  try {
    const book = await request('/decisions', 'POST', creation);
    creation = undefined;
    byId('create-dialog').close();
    byId('create-form').reset();
    byId('library-query').value = '';
    await updateLibrary({ reset: true });
    const cover = [...byId('topics').querySelectorAll('.book-cover')].find(node => node.dataset.book === book.id);
    await openBook(book.id, cover || byId('create-book'));
  } catch (error) {
    byId('create-error').textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});
byId('library-prev').addEventListener('click', () => {
  pages.pop();
  void action(updateLibrary);
});
byId('library-next').addEventListener('click', () => {
  if (!nextPage) return;
  pages.push(nextPage);
  void action(updateLibrary);
});
void action(updateLibrary);
setInterval(() => {
  if (currentBook && previewMode) openBook(currentBook, returnFocus, { background: true }).catch(() => {});
  else if (!currentBook && activePanel === 'shelf' && !document.activeElement?.closest('#topics, #library-pages')) {
    updateLibrary().catch(() => {});
  }
}, 2500);

// Local library controls share the dashboard session and the source reader.
let librarySummary;
let activePanel = 'shelf';
let previewMode = false;
let reviewFilter = 'pending';
let queueOffset = 0;
let queuePage;
let queueRequest = 0;
let selectedForRemoval;
let organizationPreview;
let previewRequest = 0;

const formatNumber = value => Number(value || 0).toLocaleString('pt-BR');
const count = (n, singular, plural = singular + 's') => formatNumber(n) + ' ' + (n === 1 ? singular : plural);

function showPanel(name) {
  if (currentBook) byId('reader-back').click();
  activePanel = name;
  document.querySelector('main').dataset.panel = name;
  for (const panel of ['shelf', 'review', 'rules']) {
    byId('open-' + panel).setAttribute('aria-pressed', String(name === panel));
  }
  byId('shelf').hidden = name !== 'shelf';
  byId('curation').hidden = name === 'shelf';
  byId('curation').open = name !== 'shelf';
  byId('review-section').hidden = name !== 'review';
  byId('configuration').hidden = name !== 'rules';
  byId('configuration').open = name === 'rules';
  if (name === 'review') void action(loadQueue);
}

function updateSummary(data) {
  const old = librarySummary;
  librarySummary = data.library;
  previewMode = data.fixture;
  const running = ['queued', 'processing'].includes(data.cycle?.state);
  byId('organization-actions').hidden = previewMode;
  byId('workspace').hidden = previewMode;
  byId('overview').hidden = previewMode || Boolean(currentBook);
  byId('note-review').hidden = previewMode;
  byId('legacy-cleanup').hidden = !previewMode;
  byId('inspect-field').hidden = !previewMode;
  byId('viewer').hidden = !previewMode;
  byId('reorganize').disabled = running || !settings.includes.length;
  byId('undo').disabled = running || !librarySummary.can_undo;
  byId('analyze').disabled = running || !settings.includes.length;
  byId('create-book').disabled = !settings.includes.length;
  byId('create-form').querySelector('[type=submit]').textContent = previewMode ? 'Criar nota' : 'Criar especialidade';
  if (previewMode) return;
  const totals = librarySummary.totals;
  const removed = totals.removed || 0;
  byId('note-count').textContent = count(totals.notes, 'nota');
  byId('category-count').textContent = count(librarySummary.categories, 'categoria');
  byId('repeat-count').textContent = count(totals.repeated, 'trecho repetido', 'trechos repetidos');
  byId('passage-count').textContent = 'Agrupados entre ' + count(totals.passages, 'trecho');
  byId('repeated-share').value = totals.passages ? totals.repeated / totals.passages : 0;
  byId('removed-count').textContent = count(removed, 'nota removida', 'notas removidas');
  byId('removed-reason').textContent = removed
    ? formatNumber(totals.removed_redundant) + ' por repetição · ' + count(totals.removed_redundant_passages, 'trecho')
    : 'Ver remoções';
  byId('pending-count').textContent = formatNumber(librarySummary.pending);
  byId('review-date').textContent = librarySummary.updated_at
    ? 'Atualizada em ' + new Date(librarySummary.updated_at).toLocaleString('pt-BR', {
      dateStyle: 'short', timeStyle: 'short'
    }) : '';
  const counts = { pending: librarySummary.pending, removed, kept: librarySummary.kept };
  const labels = { pending: 'Pendentes', removed: 'Removidas', kept: 'Mantidas' };
  for (const button of byId('review-filters').querySelectorAll('button')) {
    const key = button.dataset.review;
    button.textContent = labels[key] + ' ' + formatNumber(counts[key]);
  }
  if (!old) {
    const initial = !settings.includes.length || location.hash === '#configuration' ? 'rules'
      : ['#review', '#proposals'].includes(location.hash) ? 'review' : 'shelf';
    showPanel(initial);
  } else if (old.fingerprint !== librarySummary.fingerprint) {
    queueOffset = 0;
    if (activePanel === 'review') void action(loadQueue);
    if (currentBook) void action(() => openBook(currentBook, returnFocus, { background: true }));
    void action(() => updateLibrary({ reset: true }));
  }
}

function addRule(rule = { category: '', terms: [] }) {
  const row = element(byId('label-rules'), 'div');
  row.className = 'label-rule';
  const category = element(element(row, 'label', 'Categoria'), 'input');
  category.required = true;
  category.maxLength = 110;
  category.placeholder = 'Meta Ads';
  category.value = rule.category;
  const terms = element(element(row, 'label', 'Expressões separadas por vírgula'), 'input');
  terms.required = true;
  terms.placeholder = 'campanha, criativo, Meta Ads';
  terms.value = rule.terms.join(', ');
  const remove = element(row, 'button', 'Excluir regra');
  remove.type = 'button';
  remove.addEventListener('click', () => row.remove());
  return category;
}

function scheduleFields() {
  const frequency = byId('frequency').value;
  byId('weekday-field').hidden = frequency !== 'weekly';
  byId('time-field').hidden = frequency === 'manual';
  byId('schedule-info').textContent = frequency === 'manual'
    ? 'Use Analisar agora para atualizar a fila.'
    : 'O Brain-Scrap analisa no horário escolhido, enquanto estiver aberto.';
}

function fillRules(data) {
  const config = data.settings;
  byId('frequency').value = config.enabled ? config.frequency : 'manual';
  byId('weekday').value = String(config.weekday);
  byId('review-time').value = config.review_time;
  scheduleFields();
  for (const key of ['duplicates', 'weak', 'empty']) byId('rule-' + key).checked = config.rules[key];
  byId('label-rules').replaceChildren();
  config.rules.labels.forEach(addRule);
  byId('scope-fields').open = data.fixture || !config.includes.length;
  byId('includes').placeholder = data.capture_folder || 'Estudos';
  if (!config.includes.length && !data.fixture) byId('includes').value = data.capture_folder;
}

function readRules() {
  const frequency = byId('frequency').value;
  const labels = Array.from(byId('label-rules').children, row => {
    const [category, terms] = row.querySelectorAll('input');
    return { category: category.value.trim(), terms: terms.value.split(',').map(t => t.trim()).filter(Boolean) };
  });
  return {
    enabled: frequency !== 'manual', frequency: frequency === 'daily' ? 'daily' : 'weekly',
    weekday: Number(byId('weekday').value), review_time: byId('review-time').value,
    rules: { duplicates: byId('rule-duplicates').checked, weak: byId('rule-weak').checked,
      empty: byId('rule-empty').checked, labels }
  };
}

async function previewOrganization() {
  const pending = ++previewRequest;
  const mode = byId('group-mode').value;
  const result = byId('organization-result');
  const changes = byId('changes');
  const apply = byId('apply-organization');
  apply.disabled = true;
  changes.replaceChildren();
  result.textContent = 'Conferindo as notas…';
  try {
    const data = await request('/organization', 'POST', { action: 'preview', mode });
    if (pending !== previewRequest) return;
    organizationPreview = { mode, fingerprint: data.fingerprint };
    result.textContent = count(data.total, 'nota') + ' em ' + count(data.categories, 'categoria') + '. ' +
      (data.changes.length ? count(data.changes.length, 'mudança de categoria', 'mudanças de categoria') + '.'
        : 'As categorias já correspondem a esse agrupamento.');
    if (data.new) result.textContent += ' ' + count(data.new, 'nota nova', 'notas novas') + '.';
    if (data.changes.length) {
      const table = element(changes, 'table');
      const header = element(element(table, 'thead'), 'tr');
      for (const name of ['Nota', 'Antes', 'Depois']) element(header, 'th', name).scope = 'col';
      const rows = element(table, 'tbody');
      const titles = new Map();
      for (const item of data.changes) titles.set(item.name, (titles.get(item.name) || 0) + 1);
      for (const item of data.changes) {
        const row = element(rows, 'tr');
        const note = element(row, 'td', item.name);
        if (titles.get(item.name) > 1) {
          element(note, 'small', item.path.split('/').at(-1));
        }
        for (const value of [item.before, item.after]) element(row, 'td', value);
      }
    }
    apply.disabled = !data.changes.length && !data.new;
  } catch (error) {
    if (pending === previewRequest) result.textContent = error.message;
  }
}

async function applyOrganization(operation) {
  const dialog = byId('organization-dialog');
  const button = byId(operation === 'undo' ? 'undo' : 'apply-organization');
  const payload = operation === 'undo' ? { fingerprint: librarySummary.fingerprint } : organizationPreview;
  button.disabled = true;
  try {
    await request('/organization', 'POST', { action: operation, ...payload });
    if (dialog.open) dialog.close();
    byId('library-query').value = '';
    await refresh();
    showPanel('shelf');
    statusText.textContent = operation === 'undo' ? 'Agrupamento anterior restaurado.' : 'Notas reorganizadas.';
  } catch (error) {
    if (dialog.open) byId('organization-result').textContent = error.message;
    else statusText.textContent = error.message;
    button.disabled = false;
  }
}

function sourceUrl(item) {
  return '/source?' + new URLSearchParams({ path: item.path, revision: item.revision });
}

async function readSource(item, alternative) {
  const dialog = byId('source-dialog');
  const area = byId('source-content');
  area.replaceChildren();
  byId('source-title').textContent = alternative ? 'Comparar notas' : 'Conferir nota';
  element(area, 'p', 'Lendo o original…');
  dialog.showModal();
  try {
    const sources = await Promise.all([item, alternative].filter(Boolean).map(source => request(sourceUrl(source))));
    if (!dialog.open) return;
    area.replaceChildren();
    for (const [index, source] of sources.entries()) {
      const entry = element(area, 'div');
      element(entry, 'h3', source.name);
      const link = element(entry, 'a', 'Abrir no Obsidian');
      link.href = source.uri;
      link.addEventListener('click', event => {
        event.preventDefault();
        void action(async () => {
          const fresh = await request(sourceUrl(index ? alternative : item));
          if (link.isConnected && fresh.uri === source.uri) window.location.assign(fresh.uri);
        });
      });
      if (!alternative && Object.keys(source.highlights).length) {
        for (const [heading, quote] of Object.entries(source.highlights)) {
          element(entry, 'h4', heading);
          element(entry, 'p', quote);
        }
        const details = element(entry, 'details');
        element(details, 'summary', 'Nota completa');
        element(details, 'pre', source.text);
      } else {
        element(entry, 'pre', source.text || 'Nota vazia.');
      }
    }
  } catch (error) {
    area.replaceChildren();
    element(area, 'p', error.message);
  }
}

function reviewSelection() {
  const checks = [...byId('review-list').querySelectorAll('input[type=checkbox]')];
  const selected = checks.filter(input => input.checked);
  byId('select-page').checked = selected.length === checks.length && selected.length > 0;
  byId('select-page').indeterminate = selected.length > 0 && selected.length < checks.length;
  byId('keep-selection').disabled = !selected.length;
  byId('remove-selection').disabled = !selected.length;
  byId('remove-selection').textContent = 'Aprovar remoção' + (selected.length ? ' (' + selected.length + ')' : '');
  return queuePage.items.filter(item => selected.some(check => check.value === item.id));
}

async function decideNotes(operation, items, fingerprint = queuePage.fingerprint) {
  await request('/review', 'POST', { action: operation, targets: items.map(item => item.id), fingerprint });
  if (byId('approval-dialog').open) byId('approval-dialog').close();
  await refresh();
}

function approveNotes(items) {
  selectedForRemoval = { items, fingerprint: queuePage.fingerprint };
  byId('approval-error').textContent = '';
  const list = byId('approval-list');
  list.replaceChildren();
  for (const item of items) element(list, 'li', item.name + (item.personal ? ' (com anotação pessoal)' : ''));
  byId('approval-dialog').showModal();
}

function reviewCard(item) {
  const card = element(byId('review-list'), 'article');
  card.className = 'review-card';
  if (reviewFilter === 'pending') {
    const input = element(card, 'input');
    input.type = 'checkbox';
    input.value = item.id;
    input.setAttribute('aria-label', 'Selecionar ' + item.name);
    input.addEventListener('change', reviewSelection);
  }
  const details = element(card, 'div');
  const reasons = { duplicate: 'Texto repetido', weak: 'Possível ruído ou leitura parcial', empty: 'Sem conteúdo legível' };
  element(details, 'h3', item.name);
  element(details, 'p', item.category + ' · ' + reasons[item.reason] + ' · ' + count(item.passages, 'trecho'));
  if (item.alternative) element(details, 'p', 'Texto igual ao de “' + item.alternative_name + '”.');
  if (item.personal) element(details, 'p', 'Contém anotação pessoal ou anexo.');
  if (item.date) element(details, 'p', new Date(item.date).toLocaleString('pt-BR'));
  const actions = element(card, 'div');
  actions.className = 'actions';
  const read = element(actions, 'button', item.alternative ? 'Comparar' : 'Ler nota');
  read.addEventListener('click', () => void readSource(item, item.alternative && {
    path: item.alternative, revision: item.alternative_revision
  }));
  if (reviewFilter === 'pending') {
    element(actions, 'button', 'Manter').addEventListener('click', () => void action(() => decideNotes('keep', [item])));
    element(actions, 'button', 'Remover').addEventListener('click', () => approveNotes([item]));
  } else {
    element(actions, 'button', reviewFilter === 'removed' ? 'Restaurar' : 'Revisar de novo')
      .addEventListener('click', () => void action(() => decideNotes('restore', [item])));
  }
}

async function loadQueue() {
  const pending = ++queueRequest;
  const data = await request('/review?' + new URLSearchParams({ status: reviewFilter, offset: queueOffset }));
  if (pending !== queueRequest) return;
  queuePage = data;
  const list = byId('review-list');
  list.replaceChildren();
  byId('selection').hidden = reviewFilter !== 'pending' || !data.items.length;
  for (const button of byId('review-filters').querySelectorAll('button')) {
    button.setAttribute('aria-pressed', String(button.dataset.review === reviewFilter));
  }
  if (!data.items.length) {
    const empty = { pending: 'Nenhuma nota aguardando revisão.', removed: 'Nenhuma nota removida.', kept: 'Nenhuma decisão de manter.' };
    element(list, 'p', empty[reviewFilter]);
  }
  data.items.forEach(reviewCard);
  reviewSelection();
  byId('queue-pages').hidden = data.total <= 25;
  byId('queue-prev').disabled = queueOffset === 0;
  byId('queue-next').disabled = queueOffset + 25 >= data.total;
  byId('queue-page').textContent = (queueOffset + 1) + ' a ' + (queueOffset + data.items.length) + ' de ' + data.total;
}

function renderSynthesis(content, book) {
  const notes = new Map(book.sources.map(source => [source.path, source]));
  const reading = element(content, 'div');
  reading.className = 'synthesis';
  const overview = element(reading, 'nav');
  overview.setAttribute('aria-label', 'Assuntos da especialidade');
  for (const [index, topic] of book.synthesis.entries()) {
    const heading = element(reading, 'h3', topic.title);
    heading.tabIndex = -1;
    if (index > 0) {
      element(overview, 'button', topic.title).addEventListener('click', () => {
        heading.focus({ preventScroll: true });
        heading.scrollIntoView({ block: 'start' });
      });
    }
    let list;
    for (const line of topic.lines) {
      const bullet = line.startsWith('- ');
      if (bullet && !list) list = element(reading, 'ul');
      if (!bullet) list = null;
      const paragraph = bullet ? element(list, 'li') : element(reading, 'p');
      const text = bullet ? line.slice(2) : line;
      for (const [i, part] of text.split('**').entries()) {
        if (i % 2) element(paragraph, 'strong', part);
        else paragraph.append(document.createTextNode(part));
      }
    }
    const references = element(reading, 'div');
    references.className = 'source-meta';
    for (const path of topic.sources) {
      const source = notes.get(path);
      element(references, 'button', source.title).addEventListener('click', () => void readSource(source));
    }
    if (index === 0) reading.append(overview);
  }
}

function renderCategory(content, book) {
  const stats = book.category;
  const summary = element(content, 'p', count(book.source_total, 'nota') + ' · ' +
    count(stats.repeated, 'repetição agrupada', 'repetições agrupadas') + ' · ' +
    count(stats.removed, 'nota removida', 'notas removidas'));
  summary.className = 'book-stats';
  if (stats.removed) {
    element(content, 'p', formatNumber(stats.removed_redundant) + ' por repetição · ' +
      count(stats.removed_redundant_passages, 'trecho retirado', 'trechos retirados'));
  }
  if (book.correction_pending) element(content, 'p', 'Há notas alteradas. Use Analisar agora para atualizar a leitura.');
  if (book.synthesis?.length) {
    renderSynthesis(content, book);
  } else if (book.synthesis) {
    element(content, 'p', 'As fontes mudaram desde a última síntese. Consulte as notas abaixo.');
  } else {
    const highlights = element(content, 'div');
    highlights.className = 'highlights';
    for (const item of book.highlights) {
      const row = element(highlights, 'div');
      element(row, 'h3', item.heading);
      element(row, 'p', item.quote);
      element(row, 'button', item.title).addEventListener('click', () => void readSource(item));
    }
  }
  const notes = element(content, book.synthesis?.length ? 'details' : 'div');
  notes.className = 'category-notes';
  element(notes, book.synthesis?.length ? 'summary' : 'h3', 'Notas da especialidade');
  const search = element(element(notes, 'label', 'Buscar por título'), 'input');
  search.type = 'search';
  const list = element(notes, 'ul');
  list.className = 'reading-list';
  const more = element(notes, 'button');
  let visible = 12;
  function renderNotes() {
    const term = search.value.trim().toLocaleLowerCase('pt-BR');
    const found = book.sources.filter(source => source.title.toLocaleLowerCase('pt-BR').includes(term));
    list.replaceChildren();
    for (const source of found.slice(0, visible)) {
      const row = element(list, 'li');
      const button = element(row, 'button', source.title);
      button.addEventListener('click', () => void readSource(source));
      if (!book.synthesis?.length && source.excerpt) element(row, 'p', source.excerpt);
      if (source.signal === 'Possível ruído') element(row, 'span', source.signal).className = 'source-meta';
    }
    if (!found.length) element(list, 'li', 'Nenhuma nota encontrada.');
    more.hidden = found.length <= visible;
    more.textContent = 'Mostrar mais notas (' + (found.length - visible) + ')';
  }
  search.addEventListener('input', () => { visible = 12; renderNotes(); });
  more.addEventListener('click', () => { visible += 24; renderNotes(); });
  renderNotes();
  if (!book.total) return;
  const details = element(content, 'details');
  element(details, 'summary', count(book.total, 'trecho único', 'trechos únicos'));
  const passages = element(details, 'ol');
  passages.className = 'reading-list';
  for (const item of book.items) renderEvidence(passages, item, book.id);
  const next = element(details, 'button', 'Carregar mais trechos');
  let offset = book.next_offset;
  next.hidden = offset === null;
  next.addEventListener('click', () => void action(async () => {
    const page = await request('/library/' + encodeURIComponent(book.id) + '?offset=' + offset);
    if (!details.isConnected || page.fingerprint !== book.fingerprint) return;
    for (const item of page.items) renderEvidence(passages, item, book.id, offset);
    offset = page.next_offset;
    next.hidden = offset === null;
  }));
}

function setupLibrary() {
  for (const name of ['shelf', 'review', 'rules']) {
    byId('open-' + name).addEventListener('click', () => {
      if (name === 'review') {
        reviewFilter = 'pending';
        queueOffset = 0;
      }
      showPanel(name);
    });
  }
  byId('open-removed').addEventListener('click', () => {
    reviewFilter = 'removed';
    queueOffset = 0;
    showPanel('review');
  });
  byId('frequency').addEventListener('change', scheduleFields);
  byId('add-rule').addEventListener('click', () => addRule().focus());
  byId('reorganize').addEventListener('click', () => {
    byId('organization-dialog').showModal();
    void previewOrganization();
  });
  byId('group-mode').addEventListener('change', previewOrganization);
  byId('cancel-organization').addEventListener('click', () => byId('organization-dialog').close());
  byId('apply-organization').addEventListener('click', () => void applyOrganization('apply'));
  byId('undo').addEventListener('click', () => void applyOrganization('undo'));
  byId('close-source').addEventListener('click', () => byId('source-dialog').close());
  byId('source-dialog').addEventListener('close', () => byId('source-content').replaceChildren());
  byId('cancel-approval').addEventListener('click', () => byId('approval-dialog').close());
  byId('approve-removal').addEventListener('click', async event => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      await decideNotes('remove', selectedForRemoval.items, selectedForRemoval.fingerprint);
    } catch (error) {
      byId('approval-error').textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  for (const button of byId('review-filters').querySelectorAll('button')) {
    button.addEventListener('click', () => {
      reviewFilter = button.dataset.review;
      queueOffset = 0;
      void action(loadQueue);
    });
  }
  for (const [name, step] of [['queue-prev', -25], ['queue-next', 25]]) {
    byId(name).addEventListener('click', () => { queueOffset += step; void action(loadQueue); });
  }
  byId('select-page').addEventListener('change', event => {
    for (const input of byId('review-list').querySelectorAll('input')) input.checked = event.target.checked;
    reviewSelection();
  });
  byId('keep-selection').addEventListener('click', () => void action(() => decideNotes('keep', reviewSelection())));
  byId('remove-selection').addEventListener('click', () => approveNotes(reviewSelection()));
}

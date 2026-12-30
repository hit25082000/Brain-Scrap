const $ = s => document.querySelector(s);
const notice = message => { $('#notice').textContent = message; };
async function api(path, method='GET', body) {
  const response = await fetch(path, {method, headers: body ? {'Content-Type':'application/json'} : {}, body: body ? JSON.stringify(body) : undefined}).catch(() => {
    throw new Error('O aplicativo local não respondeu. Verifique se está aberto e tente novamente.');
  });
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Não foi possível concluir. Confira os dados e tente novamente.');
  return data;
}
async function action(button, work) {
  button.disabled = true;
  try { await work(); } catch (error) { notice(error.message); } finally { button.disabled = false; }
}
const escapeHTML = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let settings;
let connectionStatus = 'Conectando';
let registeredHotkeys = null;
function renderLive() {
  const configured = settings?.hotkeys || [];
  const registered = registeredHotkeys && configured.filter(key => registeredHotkeys[key] === 'registered');
  const keys = registered || [];
  const shortcut = settings?.desktop?.transcript_hotkey;
  const available = shortcut && registeredHotkeys?.[shortcut] === 'registered' && !configured.some(key => key.toLowerCase() === shortcut.toLowerCase());
  $('#transcript').textContent = 'Transcrição rápida' + (available ? ' · ' + shortcut : '');
  const menu = settings?.desktop?.menu_hotkey;
  const ready = menu && registeredHotkeys?.[menu] === 'registered' && !configured.includes(menu) && menu !== shortcut;
  $('#open-menu').textContent = 'Escolher captura' + (ready ? ' · ' + menu : '');
  $('#note-keys').textContent = keys.join(' ou ') || 'Sem atalho ativo';
  $('#live').textContent = connectionStatus;
}
async function refreshHotkeys() {
  const health = await api('/api/health');
  registeredHotkeys = health.hotkeys;
  renderLive();
}
let latestJobs = [];
let openNoteJobId = null;
let submittingNoteJobId = null;
const noteDrafts = new Map();
const recoveredNotes = new Map();
const noteErrors = new Map();
let historyOperations = {};
try {
  historyOperations = JSON.parse(localStorage.getItem('brain-scrap-history-operations') || '{}');
  for (const [id, value] of Object.entries(JSON.parse(localStorage.getItem('brain-scrap-history-drafts') || '{}'))) noteDrafts.set(id, value);
} catch {}
function saveHistoryDrafts() { try { localStorage.setItem('brain-scrap-history-drafts', JSON.stringify(Object.fromEntries(noteDrafts))); return true; } catch { return false; } }
function saveHistoryOperations() { localStorage.setItem('brain-scrap-history-operations', JSON.stringify(historyOperations)); }
function historyOperationKey(jobId, note) { return JSON.stringify([jobId, note]); }


function jobCard(j) {
  const source = (j.source_type || '').startsWith('x_') ? 'X' : ({youtube:'YouTube',instagram:'Instagram',file:'Arquivo'}[j.source_type] || 'Web');
  const via = j.trigger_key || {hotkey:'Atalho / aba ativa', extension:'Extensão', 'extension-page':'Texto visível', tray:'Bandeja', explorer:'Explorer', manual:'Manual', cli:'CLI', 'active-tab':'API de aba ativa'}[j.trigger] || j.trigger;
  const done = j.status === 'completed';
  const canCopy = done && j.transcription_used && j.storage_id === 'obsidian' && j.saved_path;
  const canAddNote = done && j.storage_id === 'obsidian' && j.saved_path && /\.md$/i.test(j.saved_path);
  const status = {completed:'Concluída',failed:'Falhou',queued:'Na fila',capturing:'Capturando',scraping:'Extraindo',formatting:'Organizando',transcribing:'Transcrevendo',saving:'Salvando',cancelled:'Cancelada'}[j.status] || j.status;
  const stage = {duplicate_skipped:'Já salvo (duplicata ignorada)',skipped:'Nota existente mantida',note_appended:'Nota pessoal adicionada à nota existente',partial_content:'Conteúdo parcial. Confira a publicação original.',instagram_audio_unavailable:'Áudio do reel não transcrito. Legenda salva.'}[j.stage_message];
  const message = j.status === 'failed' ? j.error || j.url : stage || '';
  const analysisStates = (settings?.thought_analysis?.model ? j.thought_analysis || [] : []).map(item => ({pending:'Análise pendente', analyzing:'Analisando', completed:'Análise concluída', error:'Análise pendente: tentativa automática'}[item.status] || 'Análise pendente'));
  const model = (j.formatted_by || '').replace(/^openai:/,'');
  const badges = [j.confidence_label, j.signal_label, j.scraper_used, j.transcription_used, j.decision_used, model === 'deterministic' ? 'Sem formatação por IA' : model, done && j.category]
    .filter(Boolean).map(value => '<span class="badge">' + escapeHTML(value) + '</span>').join('');
  const links = [];
  if (j.deep_link?.startsWith('obsidian://')) links.push('<a href="' + escapeHTML(j.deep_link) + '">Abrir no Obsidian ↗</a>');
  if (done && j.page_mode) {
    const base = '/api/jobs/' + encodeURIComponent(j.id) + '/page/';
    links.push('<a download href="' + base + 'markdown">Baixar nota .md</a>');
    if (j.page_mode !== 'markdown') {
      const label = j.page_mode === 'x_archive' ? 'Baixar post e fotos .zip' : 'Baixar site .zip';
      links.push('<a download href="' + base + 'zip">' + label + '</a>');
    }
  }
  if (j.source_type === 'youtube' || (j.source_type === 'instagram' && /\/reels?\//.test(j.url))) {
    links.push('<a href="/transcricao#url=' + encodeURIComponent(j.url) + '">Ver transcrição</a>');
  }
  const id = escapeHTML(j.id);
  const userNote = j.user_note && String(j.user_note).trim()
    ? `<div class="user-note"><span class="user-note-label">Nota pessoal</span><p>${escapeHTML(String(j.user_note).trim())}</p></div>`
    : '';
  const sourceUrl = /^https?:\/\//i.test(j.url || '') ? j.url : '';
  const recovered = (recoveredNotes.get(j.id) || []).map((entry, index) => `<div class="user-note"><p>${escapeHTML(entry.body)}</p><button type="button" data-resend-note="${id}" data-index="${index}">Reenviar captura</button> ${sourceUrl ? `<a href="${escapeHTML(sourceUrl)}" target="_blank" rel="noopener noreferrer">Reabrir fonte</a>` : ""}</div>`).join('');
  const noteForm = canAddNote && openNoteJobId === j.id
    ? `<form class="note-form" data-note-form="${id}">
        <label class="note-form-label" for="note-input-${id}">Adicionar nota pessoal</label>
        <textarea id="note-input-${id}" name="note" rows="3" placeholder="Escreva sua nota… (Ctrl+Enter para enviar)" required>${escapeHTML(noteDrafts.get(j.id) || '')}</textarea>
        <div class="note-form-actions">
          <button type="submit" class="primary">Enviar nota</button>
          <button type="button" data-cancel-note="${id}">Cancelar</button>
        </div>
        <p class="note-form-error" role="alert">${escapeHTML(noteErrors.get(j.id) || "")}</p>
      </form>`
    : '';
  return `<article class="job">
    <div class="job-body">
      <span class="badge">${escapeHTML(source)}</span><span class="badge">${escapeHTML(via)}</span><span class="pill">${escapeHTML(status)}</span>
      <h3>${escapeHTML(j.title || j.url)}</h3>
      ${message ? '<p>' + escapeHTML(message) + '</p>' : ''}
      ${userNote}
      ${analysisStates.map(value => '<p>' + escapeHTML(value) + '</p>').join('')}
      ${recovered}
      ${noteForm}
      ${(j.page_warnings || []).map(w => '<p>' + escapeHTML(w) + '</p>').join('')}
      ${j.excerpted ? '<p>Síntese parcial por limite de leitura.</p>' : ''}
      ${badges}
      ${j.saved_path ? '<p>Salvo em ' + escapeHTML(j.saved_path) + '</p>' : ''}
      ${links.join(' · ')}
      <p class="copy-status" role="status"></p>
    </div>
    <div class="actions">
      ${canAddNote ? '<button type="button" class="add-note" data-add-note="' + id + '">+ Nota</button>' : ''}
      ${done && j.confidence_label ? '<button data-personal="' + id + '">Registrar teste</button>' : ''}
      ${canCopy ? '<button class="copy-transcript" data-copy="' + id + '">Copiar transcrição</button>' : ''}
      ${j.status === 'failed' ? '<button data-retry="' + id + '">Tentar novamente</button><button type="button" data-recover-note="' + id + '">Recuperar anotação</button>' : ''}
      <button data-delete="${id}">Excluir do histórico</button>
    </div>
  </article>`;
}

function renderJobs() {
  const active = document.activeElement;
  const wasInNote = active && active.matches && active.matches('.note-form textarea');
  const selStart = wasInNote ? active.selectionStart : null;
  const selEnd = wasInNote ? active.selectionEnd : null;
  $('#count').textContent = latestJobs.length + (latestJobs.length === 1 ? ' captura' : ' capturas');
  $('#jobs').innerHTML = latestJobs.length ? latestJobs.map(jobCard).join('') : '<div class="empty">Nenhuma captura ainda. Cole um link acima ou salve um arquivo deste computador.</div>';
  if (wasInNote && openNoteJobId) {
    const ta = $('#jobs .note-form textarea');
    if (ta) {
      ta.focus();
      if (selStart !== null && selEnd !== null) ta.setSelectionRange(selStart, selEnd);
    }
  }
}

async function loadJobs() {
  latestJobs = await api('/api/jobs');
  if (!submittingNoteJobId) renderJobs();
}

$('#close-personal').onclick = () => $('#personal-test').close();
$('#personal-form').onsubmit = async e => {
  e.preventDefault();
  const form = e.currentTarget;
  const button = e.submitter;
  button.disabled = true;
  try {
    await api('/api/jobs/' + encodeURIComponent(form.dataset.job) + '/test', 'POST',
      {action: form.actionTaken.value.trim(), result: form.outcome.value.trim()});
    $('#personal-test').close();
    await loadJobs();
  } catch (error) {
    $('#personal-error').textContent = error.message;
  } finally {
    button.disabled = false;
  }
};
$('#jobs').addEventListener('click', e => {
  const addBtn = e.target.closest('[data-add-note]');
  if (addBtn) {
    e.stopImmediatePropagation();
    const id = addBtn.dataset.addNote;
    openNoteJobId = openNoteJobId === id ? null : id;
    renderJobs();
    if (openNoteJobId) $('#jobs .note-form textarea')?.focus();
    return;
  }
  const cancelBtn = e.target.closest('[data-cancel-note]');
  if (cancelBtn) {
    if (noteDrafts.get(cancelBtn.dataset.cancelNote)?.trim() && !confirm('Descartar o rascunho desta nota?')) return;
    e.stopImmediatePropagation();
    noteErrors.delete(cancelBtn.dataset.cancelNote);
    noteDrafts.delete(cancelBtn.dataset.cancelNote);
    saveHistoryDrafts();
    openNoteJobId = null;
    renderJobs();
    return;
  }
  const recover = e.target.closest('[data-recover-note]');
  if (recover) {
    e.stopImmediatePropagation();
    void action(recover, async () => {
      const rows = await api('/api/jobs/' + encodeURIComponent(recover.dataset.recoverNote) + '/pending-notes');
      recoveredNotes.set(recover.dataset.recoverNote, rows);
      if (!rows.length) notice('Não há anotação pendente.');
      renderJobs();
    });
    return;
  }
  const resend = e.target.closest('[data-resend-note]');
  if (resend) {
    e.stopImmediatePropagation();
    void action(resend, async () => {
      const job = latestJobs.find(item => item.id === resend.dataset.resendNote);
      const row = recoveredNotes.get(job.id)?.[Number(resend.dataset.index)];
      if (!row) throw new Error('Anotação indisponível.');
      await api('/api/capture', 'POST', {url: job.url, trigger: 'manual', note: row.body, submission_id: row.submission_id});
      recoveredNotes.delete(job.id); await loadJobs(); notice('Captura reenviada.');
    });
    return;
  }
  const button = e.target.closest('[data-personal]');
  if (!button) return;
  e.stopImmediatePropagation();
  $('#personal-form').reset();
  $('#personal-form').dataset.job = button.dataset.personal;
  $('#personal-note').textContent = button.closest('article').querySelector('h3').textContent;
  $('#personal-error').textContent = '';
  $('#personal-test').showModal();
});
$('#jobs').addEventListener('input', e => {
  const form = e.target.closest('[data-note-form]');
  if (!form || e.target.name !== 'note') return;
  noteDrafts.set(form.dataset.noteForm, e.target.value);
  if (!saveHistoryDrafts()) notice('Não foi possível guardar o rascunho. Copie o texto antes de sair.');
});
$('#jobs').addEventListener('keydown', e => {
  const form = e.target.closest('[data-note-form]');
  if (!form || e.target.name !== 'note') return;
  if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
    e.preventDefault();
    form.requestSubmit();
  } else if (e.key === 'Escape') {
    e.preventDefault();
    openNoteJobId = null;
    renderJobs();
  }
});
$('#jobs').addEventListener('submit', async e => {
  const form = e.target.closest('[data-note-form]');
  if (!form) return;
  e.preventDefault();
  if (submittingNoteJobId) return;
  const jobId = form.dataset.noteForm;
  const textarea = form.querySelector('textarea[name="note"]');
  const errorEl = form.querySelector('.note-form-error');
  const submitBtn = form.querySelector('button[type="submit"]');
  const controls = [...form.querySelectorAll('textarea, button')];
  const note = textarea.value.trim();
  if (!note) {
    errorEl.textContent = 'Informe uma nota não vazia.';
    textarea.focus();
    return;
  }
  errorEl.textContent = ''; noteErrors.delete(jobId);
  const originalLabel = submitBtn.textContent;
  submitBtn.textContent = 'Enviando…';
  controls.forEach(el => { el.disabled = true; });
  submittingNoteJobId = jobId;
  try {
    const key = historyOperationKey(jobId, note);
    if (!historyOperations[key]) {
      historyOperations[key] = crypto.randomUUID();
      try { saveHistoryOperations(); } catch (error) { delete historyOperations[key]; throw error; }
    }
    await api('/api/jobs/' + encodeURIComponent(jobId) + '/note', 'POST', {note, submission_id: historyOperations[key]});
    noteDrafts.delete(jobId);
    if (!saveHistoryDrafts()) { noteDrafts.set(jobId, textarea.value); throw new Error('Não foi possível atualizar o rascunho local.'); }
    const prior = historyOperations[key]; delete historyOperations[key];
    try { saveHistoryOperations(); } catch (error) { historyOperations[key] = prior; throw error; }
    openNoteJobId = null;
    submittingNoteJobId = null;
    await loadJobs();
    notice('Nota pessoal adicionada.');
  } catch (error) {
    submittingNoteJobId = null;
    noteDrafts.set(jobId, textarea.value); saveHistoryDrafts();
    controls.forEach(el => { el.disabled = false; });
    submitBtn.textContent = originalLabel;
    noteErrors.set(jobId, error.message);
    errorEl.textContent = error.message;
  }
});

async function copySavedTranscript(button) {
  const status = button.closest('.job').querySelector('.copy-status');
  const original = button.textContent;
  button.disabled = true;
  status.replaceChildren();
  try {
    const {text} = await api('/api/jobs/' + encodeURIComponent(button.dataset.copy) + '/transcript');
    try {
      await navigator.clipboard.writeText(text);
      button.textContent = 'Copiada ✓';
      status.textContent = 'Transcrição copiada.';
      setTimeout(() => { button.textContent = original; status.textContent = ''; }, 2400);
    } catch {
      const field = document.createElement('textarea');
      field.readOnly = true;
      field.value = text;
      field.setAttribute('aria-label', 'Transcrição original');
      status.append('Pressione Ctrl+C para copiar.', field);
      field.select();
    }
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}
function getValue(obj, path) { return path.split('.').reduce((a,k) => a[k], obj); }
function setValue(obj, path, value) { const parts=path.split('.'); const last=parts.pop(); parts.reduce((a,k)=>a[k],obj)[last]=value; }
function renderKeys(status) {
  $('#keys').innerHTML = Object.entries(status).map(([name, state]) => '<div class="key"><div class="key-head"><strong>'+escapeHTML(name)+'</strong><span class="key-status">'+(state.configured ? 'Configurada · '+escapeHTML(state.source) : 'Sem chave')+'</span></div><div class="key-row"><input type="password" autocomplete="off" aria-label="'+escapeHTML(name)+' value" placeholder="Informe a chave"><button type="button" data-key="'+escapeHTML(name)+'">Salvar</button><button type="button" data-clear="'+escapeHTML(name)+'">Remover</button></div></div>').join('');
}
async function loadSettings() {
  const data = await api('/api/settings'); settings=data.settings;
  $('#menu-actions').innerHTML = data.capture_menu.map(([mode,title,detail], i) =>
    '<button type="submit" value="' + escapeHTML(mode) + '"' + (['transcript', 'quick_note'].includes(mode) ? ' formnovalidate' : '') +
    '><kbd>' + (i+1) + '</kbd><span>' + escapeHTML(title) + '<small>' + escapeHTML(detail) + '</small></span></button>').join('');
  $('#open-menu').disabled = false;
  registeredHotkeys = data.hotkey_status;
  renderLive();
  for(const el of $('#settings-form').elements) {
    if(!el.name) continue;
    let value=getValue(settings,el.name);
    if(el.type==='checkbox') el.checked=value; else el.value=Array.isArray(value)?value.join(', '):value;
  }
  $('#hotkey-status').textContent = data.hotkey_status ? Object.entries(data.hotkey_status).map(([key,state]) =>
    key + (state === 'registered' ? ' ativo' : ' indisponível')).join(' · ') : 'Atalhos indisponíveis';
  for(const kind of ['transcription','formatter']) $('#'+kind+'-models').innerHTML=Object.values(data.presets[kind]).flat().map(v=>'<option value="'+escapeHTML(v)+'">').join('');
  const local = !settings.formatter.provider || !settings.formatter.model;
  $('#destination').textContent = settings.active_storage === 'obsidian'
    ? (local ? 'Nota sem IA' : 'Nota com provedor configurado') + ' · ' + settings.obsidian.vault_path + ' / ' + settings.obsidian.target_folder
    : 'Destino · ' + settings.active_storage;
  $('#change-folder').disabled = false;
  renderKeys(data.secret_status);
}
document.querySelectorAll('.tab').forEach(button=>button.addEventListener('click',()=>{
  document.querySelectorAll('.tab').forEach(b=>{b.classList.toggle('selected',b===button); b.removeAttribute('aria-current');});
  button.setAttribute('aria-current','page'); $('#activity').hidden=button.dataset.tab!=='activity'; $('#settings').hidden=button.dataset.tab!=='settings';
}));
$('#change-folder').onclick = () => {
  $('.tab[data-tab="settings"]').click();
  $('[name="obsidian.vault_path"]').focus();
};
$('#file-form').onsubmit = e => {
  e.preventDefault();
  const field = $('#file-path');
  action(e.submitter, async () => {
    const path = field.value.trim().replace(/^"(.+)"$/, '$1');
    await api('/api/capture-file', 'POST', {path,trigger:'manual'});
    field.value = '';
    $('.tab[data-tab="activity"]').click();
    notice('Arquivo na fila. Acompanhe o andamento no histórico.');
    await loadJobs();
  });
};
$('#capture').addEventListener('submit',e=>{e.preventDefault(); action(e.submitter,async()=>{await api('/api/capture','POST',{url:$('#url').value,trigger:'manual'}); $('#url').value=''; notice('Nota na fila de captura.'); await loadJobs();});});
function showMenu(url) {
  $('#menu-url').value = url;
  $('#menu-error').textContent = '';
  $('#capture-menu').showModal();
  (url ? $('#menu-actions button') : $('#menu-url')).focus();
}
$('#open-menu').onclick = () => showMenu($('#url').value.trim());
$('#close-menu').onclick = () => $('#capture-menu').close();
$('#capture-menu').onkeydown = event => {
  if (event.target === $('#menu-url') || event.ctrlKey || event.metaKey || event.altKey) return;
  const items = [...document.querySelectorAll('#menu-actions button')];
  if (/^[1-9]$/.test(event.key)) items[Number(event.key)-1]?.click();
  if (['ArrowDown', 'ArrowUp'].includes(event.key)) {
    event.preventDefault();
    const delta = event.key === 'ArrowUp' ? -1 : 1;
    items[(items.indexOf(event.target) + delta + items.length) % items.length].focus();
  }
};
$('#choose-action').onsubmit = async event => {
  event.preventDefault();
  const url = $('#menu-url').value.trim();
  const mode = event.submitter?.value || 'both';
  if (mode === 'quick_note') { location.assign('/nota-rapida'); return; }
  if (mode === 'transcript') {
    location.assign('/transcricao' + (url ? '#url=' + encodeURIComponent(url) : ''));
    return;
  }
  if (!/^https?:\/\//i.test(url)) {
    $('#menu-error').textContent = 'Cole o link HTTP ou HTTPS de uma página pública.';
    return;
  }
  const buttons = document.querySelectorAll('#menu-actions button');
  buttons.forEach(b => b.disabled = true);
  try {
    if (mode === 'auto') await api('/api/capture','POST',{url,trigger:'manual'});
    else await api('/api/capture-page','POST',{url,mode});
    $('#capture-menu').close();
    $('.tab[data-tab="activity"]').click();
    $('#url').value = '';
    notice('Captura na fila. Acompanhe o andamento no histórico.');
    await loadJobs();
  } catch (error) {
    if ($('#capture-menu').open) $('#menu-error').textContent = error.message;
    else notice(error.message);
  } finally {
    buttons.forEach(b => b.disabled = false);
  }
};
$('#transcript').onclick=()=>{
  const url = $('#url').value.trim();
  location.assign('/transcricao' + (url ? '#url=' + encodeURIComponent(url) : ''));
};
$('#active').onclick=e=>action(e.currentTarget,async()=>{await api('/api/capture/active','POST'); notice('Aba ativa na fila.'); await loadJobs();});
$('#test').onclick=e=>action(e.currentTarget,async()=>{
  const result=await api('/api/test-connections','POST');
  const checks={Obsidian:result.obsidian_vault.ok,FFmpeg:result.ffmpeg.ok,'yt-dlp':result.yt_dlp.ok,'Chave OpenAI configurada':result.secrets.OPENAI_API_KEY?.configured};
  notice(Object.entries(checks).map(([name,ok])=>name+' '+(ok?'✓':'indisponível')).join(' · '));
});
$('#jobs').onclick=e=>{const b=e.target.closest('button'); if(!b || b.dataset.personal || b.dataset.addNote || b.dataset.cancelNote || b.closest('.note-form'))return; if (b.dataset.copy) return void copySavedTranscript(b);
  if (b.dataset.delete && !confirm('Excluir esta captura do histórico? Os arquivos salvos permanecem no computador.')) return;
   action(b,async()=>{if(b.dataset.retry) await api('/api/jobs/'+encodeURIComponent(b.dataset.retry)+'/retry','POST'); else if (b.dataset.delete) {
    await api('/api/jobs/'+encodeURIComponent(b.dataset.delete),'DELETE');
    noteDrafts.delete(b.dataset.delete); saveHistoryDrafts();
    notice('Registro removido do histórico.');
  }
  await loadJobs();
  if (b.dataset.delete) $('#url').focus();});};
$('#settings-form').addEventListener('submit',e=>{e.preventDefault(); action(e.submitter,async()=>{for(const el of e.currentTarget.elements){if(!el.name)continue; setValue(settings,el.name,el.type==='checkbox'?el.checked:el.name==='hotkeys'?el.value.split(',').map(x=>x.trim()).filter(Boolean):el.value);} await api('/api/settings','PUT',settings); await loadSettings(); await refreshHotkeys(); notice('Alterações salvas.');});});
$('#keys').onclick=e=>{const b=e.target.closest('button'); if(!b)return; action(b,async()=>{let result;if(b.dataset.key){const input=b.parentElement.querySelector('input'); result=await api('/api/secrets','PUT',{name:b.dataset.key,value:input.value}); input.value='';}else {
    if (!confirm('Remover esta chave do computador?')) return;
    result=await api('/api/secrets/'+encodeURIComponent(b.dataset.clear),'DELETE');
  }renderKeys(result.secret_status);notice('Chaves atualizadas.');});};
async function initialize() {
  $('#load-error').hidden = true;
  $('#jobs').setAttribute('aria-busy', 'true');
  $('#settings-form').inert = true;
  $('[form="settings-form"]').disabled = true;
  try {
    await Promise.all([loadJobs(),loadSettings()]);
    $('#settings-form').inert = false;
    $('[form="settings-form"]').disabled = false;
  const target = new URLSearchParams(location.hash.slice(1)).get('capturar');
  if (target !== null) {
    history.replaceState(null, '', location.pathname);
    showMenu(target);
  }
  } catch (e) {
    $('#load-error span').textContent = 'Falha ao abrir o painel. ' + e.message;
    $('#load-error').hidden = false;
    $('#jobs .empty')?.replaceChildren('Histórico indisponível.');
    if (!$('#reload').disabled) $('#reload').focus();
  } finally {
    $('#jobs').setAttribute('aria-busy', 'false');
  }
}
$('#reload').onclick = e => action(e.currentTarget, initialize);
initialize();
const events=new EventSource('/api/jobs/stream');
events.onopen=()=>{connectionStatus='Conectado'; renderLive(); refreshHotkeys().catch(e=>notice(e.message));};
events.onerror=()=>{connectionStatus='Reconectando'; renderLive();};
events.onmessage=()=>loadJobs().catch(e=>notice(e.message));

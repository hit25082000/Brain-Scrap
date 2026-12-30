const form = document.querySelector('#quick-note-form');
const body = document.querySelector('#body');
const title = document.querySelector('#title');
const status = document.querySelector('#status');
const openLink = document.querySelector('#open');
const submit = form.querySelector('button');
const key = 'brain-scrap-quick-note-draft';
let watchVersion = 0;
async function watchAnalysis(id, version) {
  while (version === watchVersion) {
    await new Promise(resolve => setTimeout(resolve, 2000));
    if (version !== watchVersion) return;
    try {
      const response = await fetch('/api/quick-notes/' + encodeURIComponent(id), {cache:'no-store'});
      if (!response.ok) continue;
      const result = await response.json();
      if (version !== watchVersion) return;
      if (result.analysis_status === 'disabled') { status.textContent = 'Pensamento salvo sem análise por IA.'; return; }
      if (result.analysis_status === 'completed') { status.textContent = 'Pensamento salvo. Análise concluída.'; return; }
      status.textContent = result.analysis_status === 'error' ? 'Pensamento salvo. Análise pela assinatura indisponível; nova tentativa automática.' : 'Pensamento salvo. Análise pendente.';
    } catch {}
  }
}
let draft;
try { draft = JSON.parse(localStorage.getItem(key)); } catch {}
if (!draft || typeof draft !== 'object') draft = { id: crypto.randomUUID(), body: '', title: '' };
body.value = draft.body || '';
title.value = draft.title || '';
function persist() { try { localStorage.setItem(key, JSON.stringify(draft)); } catch {} }
function changed() {
  if (draft.body !== body.value || draft.title !== title.value) {
    watchVersion++;
    if (draft.sent) { draft.id = crypto.randomUUID(); draft.sent = false; }
    draft.body = body.value; draft.title = title.value; persist();
  }
  openLink.hidden = true;
}
body.addEventListener('input', changed);
title.addEventListener('input', changed);
form.addEventListener('submit', async event => {
  event.preventDefault();
  if (!body.value.trim()) { status.textContent = 'Escreva uma nota antes de salvar.'; body.focus(); return; }
  changed(); draft.sent = true; persist();
  submit.disabled = true; body.disabled = true; title.disabled = true; status.textContent = 'Salvando…';
  try {
    const response = await fetch('/api/quick-notes', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id: draft.id, body: draft.body, title: draft.title})});
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || 'Não foi possível salvar.');
    openLink.href = result.uri; openLink.hidden = false;
    const disabled = result.analysis_status === 'disabled';
    status.textContent = disabled ? 'Pensamento salvo sem análise por IA.' : 'Pensamento salvo. Análise pendente.';
    const version = ++watchVersion;
    if (!disabled) void watchAnalysis(result.id, version);
    body.value = ''; title.value = '';
    draft = {id: crypto.randomUUID(), body: '', title: ''};
    try { localStorage.removeItem(key); } catch {}
  } catch (error) { status.textContent = error.message || 'Não foi possível salvar. Tente novamente.'; }
  finally { submit.disabled = false; body.disabled = false; title.disabled = false; }
});
body.focus();

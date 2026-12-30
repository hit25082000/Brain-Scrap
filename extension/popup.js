const DEFAULT_BACKEND = 'http://127.0.0.1:18765';
const DRAFT_NOTE_KEY = 'brainScrapDraftNote';
const JOB_DRAFT_NOTES_KEY = 'brainScrapJobDraftNotes';
const SVG_NS = 'http://www.w3.org/2000/svg';
const $ = selector => document.querySelector(selector);
let noteDirty = false;
let jobDraftNotes = {};
let captureBusy = false;
let draftWrites = Promise.resolve();
function queueDraftWrite(fn) {
  draftWrites = draftWrites.catch(() => {}).then(fn);
  return draftWrites;
}
const NOTE_OPERATIONS_KEY = 'brainScrapNoteOperations';
let noteOperations = {};

function newSubmissionId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => { const r = Math.random() * 16 | 0; return (c === 'x' ? r : (r & 3 | 8)).toString(16); });
}
async function loadOperations() {
  try {
    const value = hasChromeLocalStorage() ? (await chrome.storage.local.get({[NOTE_OPERATIONS_KEY]: {}}))[NOTE_OPERATIONS_KEY] : JSON.parse(localStorage.getItem(NOTE_OPERATIONS_KEY) || '{}');
    if (value && typeof value === 'object' && !Array.isArray(value)) noteOperations = value;
  } catch {}
}
async function persistOperations() {
  if (hasChromeLocalStorage()) await chrome.storage.local.set({[NOTE_OPERATIONS_KEY]: {...noteOperations}});
  else if (typeof localStorage !== 'undefined') localStorage.setItem(NOTE_OPERATIONS_KEY, JSON.stringify(noteOperations));
}
async function operationId(key) {
  if (!noteOperations[key]) {
    noteOperations[key] = newSubmissionId();
    try { await persistOperations(); } catch (error) { delete noteOperations[key]; throw error; }
  }
  return noteOperations[key];
}
async function clearOperation(key) {
  const prior = noteOperations[key]; delete noteOperations[key];
  try { await persistOperations(); } catch (error) { noteOperations[key] = prior; throw error; }
}
function captureOperationKey(url, note) { return JSON.stringify(['capture', url, note]); }


async function baseUrl() {
  const { backendUrl = DEFAULT_BACKEND } = await chrome.storage.local.get({ backendUrl: DEFAULT_BACKEND });
  return String(backendUrl || DEFAULT_BACKEND).replace(/\/+$/, '');
}

function setConnection(online) {
  const node = $('#connection');
  node.className = `connection ${online ? 'online' : 'offline'}`;
  node.querySelector('span').textContent = online ? 'Online' : 'Offline';
  $('#offline').hidden = online;
}

function ensureBackendRunning() {
  return new Promise((resolve, reject) => {
    chrome.runtime.sendNativeMessage('com.brain_scrap.community', { action: 'launch' }, response => {
      const error = chrome.runtime.lastError;
      if (error) return reject(new Error('Native host is not registered. Run Install Extension Auto-Launch.bat.'));
      if (!response?.ok) return reject(new Error(response?.message || 'Brain-Scrap could not start.'));
      resolve(response);
    });
  });
}

function safeUrl(value) {
  try { const url = new URL(value); return ['http:', 'https:'].includes(url.protocol) ? url : null; }
  catch { return null; }
}

function sourceLabel(job) {
  const type = String(job.source_type || '').toLowerCase();
  const hostname = safeUrl(job.url || '')?.hostname || '';
  if (type.startsWith('x_') || /(^|\.)x\.com$|(^|\.)twitter\.com$/i.test(hostname)) return 'X';
  if (type === 'youtube' || /(^|\.)youtube\.com$|(^|\.)youtu\.be$/i.test(hostname)) return 'YouTube';
  if (type === 'instagram' || /(^|\.)instagram\.com$/i.test(hostname)) return 'Instagram';
  return 'Web';
}

function statusLabel(status) {
  return String(status || 'unknown').replaceAll('_', ' ');
}

function addText(parent, tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  element.textContent = text;
  parent.append(element);
  return element;
}

function createIcon(paths, size = 13, strokeWidth = 1.75) {
  if (typeof document.createElementNS !== 'function') return null;
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', 'icon');
  svg.setAttribute('width', String(size));
  svg.setAttribute('height', String(size));
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', String(strokeWidth));
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  for (const d of paths) {
    const path = document.createElementNS(SVG_NS, 'path');
    path.setAttribute('d', d);
    svg.append(path);
  }
  return svg;
}

function buttonLabelNode(button) {
  const label = button?.querySelector?.('.btn-label');
  return label && label !== button ? label : null;
}

function getButtonLabel(button) {
  const node = buttonLabelNode(button);
  return node ? node.textContent : button.textContent;
}

function setButtonLabel(button, text) {
  const node = buttonLabelNode(button);
  if (node) node.textContent = text;
  else button.textContent = text;
}

function setButtonBusy(button, busy) {
  button.disabled = busy;
  if (busy) button.setAttribute?.('aria-busy', 'true');
  else button.removeAttribute?.('aria-busy');
}

function hasChromeLocalStorage() {
  return typeof chrome !== 'undefined'
    && Boolean(chrome?.storage?.local
      && typeof chrome.storage.local.get === 'function'
      && typeof chrome.storage.local.set === 'function');
}

function readLocalStorageDraft() {
  try {
    if (typeof localStorage !== 'undefined' && typeof localStorage.getItem === 'function') {
      return localStorage.getItem(DRAFT_NOTE_KEY) || '';
    }
  } catch {}
  return '';
}

function writeLocalStorageDraft(value) {
  try {
    if (typeof localStorage === 'undefined') return;
    if (value) localStorage.setItem?.(DRAFT_NOTE_KEY, value);
    else localStorage.removeItem?.(DRAFT_NOTE_KEY);
  } catch {}
}

async function loadDraftNote() {
  if (hasChromeLocalStorage()) {
    try {
      const stored = await chrome.storage.local.get({ [DRAFT_NOTE_KEY]: '' });
      const value = stored?.[DRAFT_NOTE_KEY];
      if (typeof value === 'string') return value;
    } catch {}
  }
  return readLocalStorageDraft();
}

async function clearDraftNote() {
  if (hasChromeLocalStorage()) {
    try {
      if (typeof chrome.storage.local.remove === 'function') {
        await chrome.storage.local.remove(DRAFT_NOTE_KEY);
        return;
      }
      if (typeof chrome.storage.local.set === 'function') {
        await chrome.storage.local.set({ [DRAFT_NOTE_KEY]: '' });
        return;
      }
    } catch (error) { throw error; }
  }
  writeLocalStorageDraft('');
}

async function saveDraftNote(value) {
  const text = typeof value === 'string' ? value : '';
  if (!text) return clearDraftNote();
  if (hasChromeLocalStorage() && typeof chrome.storage.local.set === 'function') {
    try {
      await chrome.storage.local.set({ [DRAFT_NOTE_KEY]: text });
      return;
    } catch (error) { throw error; }
  }
  writeLocalStorageDraft(text);
}

async function restoreCaptureNote() {
  const field = $('#capture-note');
  if (!field || !('value' in field)) return;
  const draft = await loadDraftNote();
  if (!noteDirty && !field.value && draft) field.value = draft;
}

function readCaptureNote() {
  const field = $('#capture-note');
  return typeof field?.value === 'string' ? field.value.trim() : '';
}

async function clearCaptureNote() {
  noteDirty = true;
  const field = $('#capture-note');
  await clearDraftNote();
  if (field && 'value' in field) field.value = '';
}

function sanitizeJobDraftMap(raw) {
  const result = {};
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return result;
  for (const [key, value] of Object.entries(raw)) {
    if (key && typeof value === 'string' && value.length > 0) result[key] = value;
  }
  return result;
}

function readLocalStorageJobDrafts() {
  try {
    if (typeof localStorage !== 'undefined' && typeof localStorage.getItem === 'function') {
      const raw = localStorage.getItem(JOB_DRAFT_NOTES_KEY);
      if (raw) return sanitizeJobDraftMap(JSON.parse(raw));
    }
  } catch {}
  return {};
}

function writeLocalStorageJobDrafts(drafts) {
  try {
    if (typeof localStorage === 'undefined') return;
    if (Object.keys(drafts).length > 0) {
      localStorage.setItem?.(JOB_DRAFT_NOTES_KEY, JSON.stringify(drafts));
    } else {
      localStorage.removeItem?.(JOB_DRAFT_NOTES_KEY);
    }
  } catch {}
}

async function loadJobDraftNotes() {
  if (hasChromeLocalStorage()) {
    try {
      const stored = await chrome.storage.local.get({ [JOB_DRAFT_NOTES_KEY]: {} });
      const value = stored?.[JOB_DRAFT_NOTES_KEY];
      if (value && typeof value === 'object' && !Array.isArray(value)) {
        jobDraftNotes = sanitizeJobDraftMap(value);
        return jobDraftNotes;
      }
    } catch {}
  }
  jobDraftNotes = readLocalStorageJobDrafts();
  return jobDraftNotes;
}

async function saveJobDraftNote(jobId, value) {
  if (!jobId) return;
  const text = typeof value === 'string' ? value : '';
  if (text) jobDraftNotes[jobId] = text;
  else delete jobDraftNotes[jobId];
  const snapshot = { ...jobDraftNotes };
  if (hasChromeLocalStorage()) {
    try {
      if (Object.keys(snapshot).length === 0 && typeof chrome.storage.local.remove === 'function') {
        await chrome.storage.local.remove(JOB_DRAFT_NOTES_KEY);
        return;
      }
      if (typeof chrome.storage.local.set === 'function') {
        await chrome.storage.local.set({ [JOB_DRAFT_NOTES_KEY]: snapshot });
        return;
      }
    } catch (error) { throw error; }
  }
  writeLocalStorageJobDrafts(snapshot);
}

async function submitJobNote(jobId, input, sendButton, form, toggleButton) {
  const note = typeof input?.value === 'string' ? input.value.trim() : '';
  if (sendButton.disabled) return;
  if (!note) {
    setNotice('Enter a note before sending.', true);
    input?.focus?.();
    return;
  }
  setButtonBusy(sendButton, true);
  input.disabled = true;
  const oldLabel = getButtonLabel(sendButton);
  setButtonLabel(sendButton, 'Saving…');
  setNotice('');
  try {
    await queueDraftWrite(() => saveJobDraftNote(jobId, input.value));
    const base = await baseUrl();
    const key = JSON.stringify(['job', jobId, note]);
    const submission_id = await operationId(key);
    const send = () => fetch(`${base}/api/jobs/${encodeURIComponent(jobId)}/note`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ note, submission_id }),
    });
    let response;
    try {
      response = await send();
    } catch (error) {
      if (!(error instanceof TypeError)) throw error;
      await ensureBackendRunning();
      response = await send();
    }
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      throw new Error(typeof detail?.detail === 'string' && detail.detail ? detail.detail : `Could not add note (${response.status}).`);
    }
    await saveJobDraftNote(jobId, '');
    try { await clearOperation(key); } catch (error) { await saveJobDraftNote(jobId, input.value); throw error; }
    input.value = '';
    form.hidden = true;
    toggleButton?.setAttribute?.('aria-expanded', 'false');
    toggleButton?.classList?.toggle('is-open', false);
    toggleButton?.classList?.toggle('has-draft', false);
    setNotice('Note added!');
    await loadJobs();
  } catch (error) {
    setNotice(error.message || 'Could not add note.', true);
  } finally {
    setButtonBusy(sendButton, false);
    input.disabled = false;
    setButtonLabel(sendButton, oldLabel);
  }
}

function renderJobs(jobs) {
  const list = $('#recent-list');
  list.replaceChildren();
  if (!jobs.length) { addText(list, 'p', 'empty', 'Nothing captured yet. Save a source to start your inbox.'); return; }
  for (const job of jobs.slice(0, 15)) {
    const item = document.createElement('article');
    item.className = 'capture-item';
    const heading = job.title || job.url || 'Untitled source';
    addText(item, 'div', 'item-title', heading);
    addText(item, 'div', 'item-url', job.url || '');
    const badges = document.createElement('div'); badges.className = 'meta-row';
    const statusText = job.stage_message === 'duplicate_skipped'
      ? 'Already saved (duplicate skipped)'
      : job.stage_message === 'note_appended'
        ? 'Note added'
        : statusLabel(job.status);
    const status = addText(badges, 'span', `badge status-${String(job.status || '').toLowerCase()}`, statusText);
    status.setAttribute('aria-label', `Status: ${statusLabel(job.status)}`);
    addText(badges, 'span', 'badge', sourceLabel(job));
    if (job.scraper_used) addText(badges, 'span', 'badge', job.scraper_used);
    if (job.transcription_used) addText(badges, 'span', 'badge', job.transcription_used);
    if (job.category) addText(badges, 'span', 'badge category', job.category);
    item.append(badges);
    const userNote = typeof job.user_note === 'string' ? job.user_note.trim() : '';
    if (userNote) {
      const noteEl = addText(item, 'p', 'item-note', userNote);
      noteEl.title = userNote;
    }
    if (job.stage_message === 'duplicate_skipped') addText(item, 'p', 'item-message', 'Already saved (duplicate skipped)');
    if (job.stage_message === 'note_appended') addText(item, 'p', 'item-message', 'Note added to existing capture.');
    for (const entry of job.thought_analysis || []) {
      const label = {pending:'Análise pendente', analyzing:'Analisando', completed:'Análise concluída', error:'Análise pendente: tentativa automática'}[entry.status] || 'Análise pendente';
      addText(item, 'p', 'item-message', label);
    }
    if (job.stage_message === 'partial_content') addText(item, 'p', 'item-message', 'Partial content; check the original source.');
    if (job.stage_message === 'instagram_audio_unavailable') addText(item, 'p', 'item-message', 'Reel audio was not transcribed; the caption was saved.');
    if (job.status === 'failed' && job.error) addText(item, 'p', 'item-message', job.error);
    if (job.saved_path) addText(item, 'span', 'saved-path', job.saved_path);
    const actions = document.createElement('div'); actions.className = 'item-actions';
    if (job.status === 'completed' && job.transcription_used && job.storage_id === 'obsidian' && job.saved_path) {
      const copy = document.createElement('button');
      copy.className = 'copy-transcript';
      copy.type = 'button';
      const copyIcon = createIcon([
        'M8 8m0 2a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-8a2 2 0 0 1-2-2z',
        'M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2',
      ], 13);
      if (copyIcon) copy.append(copyIcon);
      addText(copy, 'span', 'btn-label', 'Copiar transcrição');
      copy.addEventListener('click', async () => {
        setButtonBusy(copy, true);
        try {
          const response = await fetch((await baseUrl()) + '/api/jobs/' + encodeURIComponent(job.id) + '/transcript', { cache: 'no-store' });
          const data = await response.json();
          if (!response.ok) throw new Error(data.detail || 'Transcrição indisponível.');
          await navigator.clipboard.writeText(data.text);
          setButtonLabel(copy, 'Copiada ✓');
          setTimeout(() => { setButtonLabel(copy, 'Copiar transcrição'); }, 2400);
        } catch (error) {
          setNotice(error.name === 'NotAllowedError' ? 'Permita a cópia ou use o painel local.' : error.message, true);
        } finally { setButtonBusy(copy, false); }
      });
      actions.append(copy);
    }
    if (job.deep_link && String(job.deep_link).startsWith('obsidian://')) {
      const open = document.createElement('a');
      open.href = job.deep_link;
      const openIcon = createIcon([
        'M15 3h6v6',
        'M10 14 21 3',
        'M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6',
      ], 13);
      if (openIcon) open.append(openIcon);
      addText(open, 'span', 'btn-label', 'Open in Obsidian');
      open.addEventListener('click', event => { event.preventDefault(); void chrome.tabs.create({ url: job.deep_link }); });
      actions.append(open);
    }
    if (job.status === 'failed') {
      const retry = document.createElement('button');
      retry.type = 'button';
      const retryIcon = createIcon([
        'M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8',
        'M21 3v5h-5',
      ], 13);
      if (retryIcon) retry.append(retryIcon);
      addText(retry, 'span', 'btn-label', 'Retry');
      retry.addEventListener('click', () => retryJob(job.id, retry));
      actions.append(retry);
      const recover = document.createElement('button');
      recover.type = 'button'; recover.textContent = 'Recuperar anotação';
      recover.addEventListener('click', () => void recoverCaptureNote(job, item, recover));
      actions.append(recover);
    }
    let inlineForm = null;
    const canAddNote = Boolean(
      job.id
      && (job.status === 'completed' || job.status === 'done')
      && (job.saved_path || job.deep_link)
    );
    if (canAddNote) {
      const addNoteBtn = document.createElement('button');
      addNoteBtn.className = 'add-note-btn';
      addNoteBtn.type = 'button';
      addNoteBtn.setAttribute('title', 'Add note to this capture');
      addNoteBtn.setAttribute('aria-label', 'Add note to this capture');
      addNoteBtn.setAttribute('aria-expanded', 'false');
      const addNoteIcon = createIcon([
        'M12 20h9',
        'M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z',
      ], 13, 1.8);
      if (addNoteIcon) addNoteBtn.append(addNoteIcon);
      addText(addNoteBtn, 'span', 'btn-label', 'Add note');
      if (jobDraftNotes[job.id]) addNoteBtn.classList?.toggle('has-draft', true);

      inlineForm = document.createElement('form');
      inlineForm.className = 'inline-note-form';
      inlineForm.hidden = true;

      const noteInput = document.createElement('textarea');
      noteInput.className = 'inline-note-input';
      noteInput.rows = 2;
      noteInput.placeholder = 'Add a note (auto-formatted on save)…';
      noteInput.setAttribute('aria-label', 'Add note to this capture');

      const formActions = document.createElement('div');
      formActions.className = 'inline-note-actions';

      const cancelBtn = document.createElement('button');
      cancelBtn.className = 'inline-note-cancel';
      cancelBtn.type = 'button';
      cancelBtn.setAttribute('title', 'Cancel');
      cancelBtn.setAttribute('aria-label', 'Cancel');
      const cancelIcon = createIcon([
        'M18 6 6 18',
        'm6 6 12 12',
      ], 13, 1.8);
      if (cancelIcon) cancelBtn.append(cancelIcon);

      const sendBtn = document.createElement('button');
      sendBtn.className = 'inline-note-send';
      sendBtn.type = 'submit';
      sendBtn.setAttribute('title', 'Send note');
      sendBtn.setAttribute('aria-label', 'Send note');
      const sendIcon = createIcon([
        'M3.714 3.048a.498.498 0 0 0-.683.627l2.843 7.627a2 2 0 0 1 0 1.396l-2.842 7.627a.498.498 0 0 0 .682.627l18-8.5a.5.5 0 0 0 0-.904z',
        'M6 12h16',
      ], 13, 1.8);
      if (sendIcon) sendBtn.append(sendIcon);
      addText(sendBtn, 'span', 'btn-label', 'Send');

      formActions.append(cancelBtn, sendBtn);
      inlineForm.append(noteInput, formActions);

      const closeInlineForm = () => {
        inlineForm.hidden = true;
        addNoteBtn.setAttribute('aria-expanded', 'false');
        addNoteBtn.classList?.toggle('is-open', false);
      };

      addNoteBtn.addEventListener('click', () => {
        const opening = inlineForm.hidden;
        inlineForm.hidden = !opening;
        addNoteBtn.setAttribute('aria-expanded', String(opening));
        addNoteBtn.classList?.toggle('is-open', opening);
        if (opening) {
          if (!noteInput.value && jobDraftNotes[job.id]) {
            noteInput.value = jobDraftNotes[job.id];
          }
          noteInput.focus?.();
        }
      });

      noteInput.addEventListener('input', () => {
        const value = noteInput.value;
        void queueDraftWrite(() => saveJobDraftNote(job.id, value)).catch(() => setNotice('Não foi possível guardar o rascunho local.', true));
        addNoteBtn.classList?.toggle('has-draft', Boolean(noteInput.value.trim()));
      });

      noteInput.addEventListener('keydown', event => {
        if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
          event.preventDefault?.();
          void submitJobNote(job.id, noteInput, sendBtn, inlineForm, addNoteBtn);
        } else if (event.key === 'Escape') {
          event.preventDefault?.();
          closeInlineForm();
        }
      });

      cancelBtn.addEventListener('click', closeInlineForm);

      inlineForm.addEventListener('submit', event => {
        event.preventDefault?.();
        void submitJobNote(job.id, noteInput, sendBtn, inlineForm, addNoteBtn);
      });

      actions.append(addNoteBtn);
    }
    if (actions.childElementCount) item.append(actions);
    if (inlineForm) item.append(inlineForm);
    list.append(item);
  }
}

async function loadJobs() {
  try {
    const response = await fetch(`${await baseUrl()}/api/jobs`);
    if (!response.ok) throw new Error('Could not load recent captures.');
    const jobs = await response.json();
    renderJobs(Array.isArray(jobs) ? jobs : []);
    setConnection(true);
    return true;
  } catch {
    setConnection(false);
    $('#recent-list').replaceChildren();
    addText($('#recent-list'), 'p', 'empty', 'Recent captures will appear when Brain-Scrap is online.');
    return false;
  }
}

function setNotice(message, error = false) {
  const notice = $('#notice'); notice.textContent = message; notice.classList.toggle('error', error);
}

async function submitCapture(url, button, recovery = null) {
  if (captureBusy) return;
  if (!safeUrl(url)) { setNotice('Enter a valid http or https URL.', true); return; }
  captureBusy = true;
  setButtonBusy(button, true);
  const noteField = $('#capture-note'); noteField.disabled = true;
  const oldLabel = getButtonLabel(button);
  setButtonLabel(button, 'Saving…');
  setNotice('');
  try {
    const base = await baseUrl();
    const note = recovery?.body ?? readCaptureNote();
    if (note) await queueDraftWrite(() => saveDraftNote(noteField.value));
    const key = note ? captureOperationKey(url, note) : null;
    const payload = note ? { url, trigger: 'extension', note, submission_id: recovery?.submission_id || await operationId(key) } : { url, trigger: 'extension' };
    const send = () => fetch(`${base}/api/capture`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
    });
    let response;
    try {
      response = await send();
    } catch (error) {
      if (!(error instanceof TypeError)) throw error;
      await ensureBackendRunning();
      response = await send();
    }
    if (!response.ok) throw new Error(`Capture could not start (${response.status}).`);
    await clearCaptureNote();
    if (key) {
      try { await clearOperation(key); } catch (error) { noteField.value = note; await saveDraftNote(note); throw error; }
    }
    setNotice('Source added. Processing will continue in the background.');
    $('#manual-url').value = '';
    await loadJobs();
  } catch (error) { setNotice(error.message || 'Brain-Scrap could not save this source.', true); setConnection(false); }
  finally { captureBusy = false; noteField.disabled = false; setButtonBusy(button, false); setButtonLabel(button, oldLabel); }
}

async function submitVisiblePage(tab, button) {
  if (captureBusy) return;
  captureBusy = true;
  const noteField = $('#capture-note'); noteField.disabled = true;
  setButtonBusy(button, true);
  const oldLabel = getButtonLabel(button);
  setButtonLabel(button, 'Reading…');
  setNotice('');
  try {
    const [injected] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: () => {
        const root = document.querySelector('article') || document.querySelector('main') || document.body;
        const text = (root?.innerText || '').trim();
        return { url: location.href, title: document.title.slice(0, 512), text: text.slice(0, 200000) };
      },
    });
    const page = injected?.result;
    if (!page || !page.text || page.url !== tab.url || !safeUrl(page.url)) throw new Error('The page changed or has no visible text. Open it and try again.');
    const base = await baseUrl();
    const note = readCaptureNote();
    if (note) await queueDraftWrite(() => saveDraftNote(noteField.value));
    const key = note ? captureOperationKey(page.url, note) : null;
    const payload = note ? { ...page, note, submission_id: await operationId(key) } : page;
    const send = () => fetch(`${base}/api/capture-visible-page`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
    });
    let response;
    try { response = await send(); }
    catch (error) {
      if (!(error instanceof TypeError)) throw error;
      await ensureBackendRunning(); response = await send();
    }
    if (!response.ok) throw new Error(`Visible text could not be captured (${response.status}).`);
    await clearCaptureNote();
    if (key) {
      try { await clearOperation(key); } catch (error) { noteField.value = note; await saveDraftNote(note); throw error; }
    }
    setNotice('Visible text added. Processing will continue in the background.');
    await loadJobs();
  } catch (error) { setNotice(error.message || 'Could not read the active tab.', true); }
  finally { captureBusy = false; noteField.disabled = false; setButtonBusy(button, false); setButtonLabel(button, oldLabel); }
}

async function recoverCaptureNote(job, item, button) {
  setButtonBusy(button, true);
  try {
    const response = await fetch(`${await baseUrl()}/api/jobs/${encodeURIComponent(job.id)}/pending-notes`);
    if (!response.ok) throw new Error('Não foi possível recuperar a anotação.');
    const pending = await response.json();
    if (!pending.length) { setNotice('Não há anotação pendente.'); return; }
    for (const entry of pending) {
      const region = document.createElement('div');
      addText(region, 'p', 'item-note', entry.body);
      const resend = document.createElement('button'); resend.type = 'button'; resend.textContent = 'Reenviar captura';
      resend.addEventListener('click', async () => {
        $('#capture-note').value = entry.body; $('#manual-url').value = job.url;
        const key = captureOperationKey(job.url, entry.body);
        noteOperations[key] = entry.submission_id; await persistOperations();
        await saveDraftNote(entry.body); await submitCapture(job.url, resend, entry);
      });
      region.append(resend);
      const source = safeUrl(job.url);
      if (source) {
        const reopen = document.createElement('a'); reopen.href = source.href; reopen.textContent = 'Reabrir fonte';
        reopen.addEventListener('click', event => { event.preventDefault(); void chrome.tabs.create({url: source.href}); });
        region.append(reopen);
      }
      item.append(region);
    }
    button.hidden = true;
  } catch (error) { setNotice(error.message, true); }
  finally { setButtonBusy(button, false); }
}

async function retryJob(id, button) {
  setButtonBusy(button, true);
  try {
    const response = await fetch(`${await baseUrl()}/api/jobs/${encodeURIComponent(id)}/retry`, { method: 'POST' });
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      throw new Error(typeof detail.detail === 'string' ? detail.detail : 'Retry could not start.');
    }
    setNotice('Capture restarted.'); await loadJobs();
  } catch (error) { setNotice(error.message, true); }
  finally { setButtonBusy(button, false); }
}

function videoLink(active) {
  if (!active || active.username || active.password) return '';
  const host = active.hostname.replace(/^(?:www|m|music)\./, '');
  const path = active.pathname.replace(/\/$/, '');
  if (host === 'instagram.com') {
    const reel = path.match(/^\/reels?\/([\w-]+)$/);
    return reel ? 'https://www.instagram.com/reel/' + reel[1] + '/' : '';
  }
  let id;
  if (host === 'youtu.be') id = path.slice(1);
  if (host === 'youtube.com') id = path === '/watch' ? active.searchParams.get('v') : path.match(/^\/(?:shorts|live)\/([\w-]+)$/)?.[1];
  return id && /^[\w-]{1,64}$/.test(id) ? 'https://www.youtube.com/watch?v=' + id : '';
}

async function openTranscript(active, button, chooser = false, quickNote = false) {
  setButtonBusy(button, true);
  try {
    const base = await baseUrl();
    const local = new URL(base);
    if (local.protocol !== 'http:' || !['localhost', '127.0.0.1'].includes(local.hostname)) {
      throw new Error('Selecione o servidor local nas configurações.');
    }
    try { await fetch(base + '/api/health'); }
    catch { await ensureBackendRunning(); }
    if (quickNote) { await chrome.tabs.create({ url: base + '/nota-rapida' }); return; }
    if (chooser) {
      await chrome.tabs.create({ url: base + '/#capturar=' + encodeURIComponent(active || '') });
      return;
    }
    const video = videoLink(active);
    const fragment = video ? '#url=' + encodeURIComponent(video) : '';
    await chrome.tabs.create({ url: base + '/transcricao' + fragment });
  } catch (error) { setNotice(error.message, true); }
  finally { setButtonBusy(button, false); }
}

function suggestionElement(parent, tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  parent.append(node);
  return node;
}

function appendSpecialityCard(list, suggestion, index) {
  const card = document.createElement('article');
  card.className = 'speciality-card';
  suggestionElement(card, 'h3', (suggestion.kind === 'split' ? 'Dividir ' : 'Criar ') + suggestion.name);
  const view = suggestionElement(card, 'button', 'Visualizar');
  view.type = 'button';
  view.className = 'text-button';
  const detail = document.createElement('div');
  detail.id = 'speciality-detail-' + index;
  detail.hidden = true;
  view.setAttribute('aria-controls', detail.id);
  view.setAttribute('aria-expanded', 'false');
  view.addEventListener('click', () => {
    detail.hidden = !detail.hidden;
    view.setAttribute('aria-expanded', String(!detail.hidden));
    view.textContent = detail.hidden ? 'Visualizar' : 'Recolher';
  });
  suggestionElement(detail, 'h4', 'Por que foi sugerida?');
  suggestionElement(detail, 'p', suggestion.reason);
  if (suggestion.sources) suggestionElement(detail, 'p', suggestion.sources + ' fontes distintas');
  suggestionElement(detail, 'h4', 'Subtópicos');
  const subtopics = document.createElement('ul');
  for (const item of suggestion.subtopics) {
    suggestionElement(subtopics, 'li', item.name + (item.sources ? ' · ' + item.sources + ' fontes' : ''));
  }
  detail.append(subtopics);
  suggestionElement(detail, 'h4', 'Fontes e evidências');
  const evidence = document.createElement('ul');
  for (const item of suggestion.evidence) suggestionElement(evidence, 'li', item.name + ' · linha ' + item.line);
  detail.append(evidence);
  card.append(detail);
  list.append(card);
}

async function initializeSpeciality() {
  const list = $('#speciality-list');
  if (!list || !chrome.runtime?.id) return;
  const more = $('#speciality-more');
  const manage = $('#speciality-manage');
  let backend;
  try {
    backend = new URL(await baseUrl());
    if (backend.protocol !== 'http:' || !['localhost', '127.0.0.1'].includes(backend.hostname) ||
        backend.username || backend.password || backend.pathname !== '/' || backend.search || backend.hash) throw Error();
  } catch {
    list.textContent = 'Selecione o servidor local nas configurações.';
    return;
  }
  manage.href = backend.origin + '/speciality-audition';
  manage.hidden = false;
  manage.addEventListener('click', event => {
    event.preventDefault();
    void chrome.tabs.create({ url: manage.href });
  });
  let cursor = 0;
  const load = async () => {
    more.disabled = true;
    try {
      const response = await fetch(backend.origin + '/api/speciality-audition/extension?cursor=' + cursor, {
        method: 'POST', cache: 'no-store', credentials: 'omit', redirect: 'error'
      });
      if (!response.ok) throw Error();
      const data = await response.json();
      $('#speciality-fixture').hidden = !data.fixture;
      if (data.fixture) manage.href = backend.origin + '/speciality-audition#proposals';
      const summary = $('#speciality-summary');
      if (summary && data.library) {
        summary.hidden = false;
        summary.replaceChildren();
        const categories = data.library.categories;
        const pending = data.library.pending;
        suggestionElement(summary, 'span', categories + (categories === 1 ? ' especialidade' : ' especialidades'));
        const review = suggestionElement(summary, 'a', 'Revisar ' + pending + (pending === 1 ? ' nota' : ' notas'));
        review.href = backend.origin + '/speciality-audition#review';
        review.className = 'text-button';
        review.addEventListener('click', event => {
          event.preventDefault();
          void chrome.tabs.create({ url: review.href });
        });
      }
      if (cursor === 0) list.replaceChildren();
      if (data.message) suggestionElement(list, 'p', data.message).className = 'empty';
      data.suggestions.forEach((suggestion, index) => appendSpecialityCard(list, suggestion, cursor + index));
      cursor = data.next_cursor;
      more.hidden = cursor === null;
    } catch {
      if (cursor === 0) list.textContent = 'Sugestões indisponíveis. Confira se o Brain-Scrap local está aberto e atualizado.';
      else more.textContent = 'Tentar carregar mais sugestões';
    } finally {
      more.disabled = false;
    }
  };
  more.addEventListener('click', () => void load());
  await load();
}

async function initialize() {
  void initializeSpeciality();
  const noteField = $('#capture-note');
  if (noteField?.addEventListener) {
    noteField.addEventListener('input', () => {
      noteDirty = true;
      const value = noteField.value;
      void queueDraftWrite(() => saveDraftNote(value)).catch(() => setNotice('Não foi possível guardar o rascunho local.', true));
    });
  }
  await loadOperations();
  const draftRestore = restoreCaptureNote();
  const jobDraftsRestore = loadJobDraftNotes();
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const active = safeUrl(tab?.url || '');
  if (typeof chrome.runtime?.sendMessage === 'function') {
    try { await initializeMeeting(tab); }
    catch (error) {
      const panel = $('#meeting-panel');
      if (panel) panel.hidden = false;
      $('#meeting-status').textContent = error.message || 'Gravação indisponível.';
    }
  }
  $('#active-url').textContent = active ? active.href : 'This browser page cannot be captured as a web source.';
  $('#capture-page').disabled = !active;
  $('#quick-note').addEventListener('click', event => void openTranscript(active, event.currentTarget, false, true));
  $('#quick-transcript').addEventListener('click', event => void openTranscript(active, event.currentTarget));
  $('#choose-capture').addEventListener('click', event => void openTranscript(active, event.currentTarget, true));
  $('#capture-visible').disabled = !active || !tab?.id;
  $('#capture-page').addEventListener('click', () => { if (active) void submitCapture(active.href, $('#capture-page')); });
  $('#capture-visible').addEventListener('click', () => { if (active && tab?.id) void submitVisiblePage(tab, $('#capture-visible')); });
  $('#manual-form').addEventListener('submit', event => { event.preventDefault(); void submitCapture($('#manual-url').value.trim(), $('#manual-form button')); });
  $('#refresh').addEventListener('click', () => void loadJobs());
  $('#start-app').addEventListener('click', async event => {
    const button = event.currentTarget;
    setButtonBusy(button, true);
    setButtonLabel(button, 'Starting…');
    $('#native-hint').hidden = true;
    try {
      await ensureBackendRunning();
      setNotice('Brain-Scrap is ready.');
      await loadJobs();
    } catch (error) {
      $('#native-hint').hidden = false;
      setNotice(error.message || 'Brain-Scrap could not start.', true);
    } finally { setButtonBusy(button, false); setButtonLabel(button, 'Start Brain-Scrap App'); }
  });
  $('#web-app').href = `${await baseUrl()}/`;
  await draftRestore;
  await jobDraftsRestore;
  if (typeof setInterval === 'function') {
    setInterval(() => {
      if (!captureBusy && !document.querySelector('.inline-note-form:not([hidden])')) void loadJobs();
    }, 5000);
  }
  await loadJobs();
}

async function initializeMeeting(tab) {
  const panel = $('#meeting-panel');
  const start = $('#meeting-start');
  const stop = $('#meeting-stop');
  const mute = $('#meeting-mute');
  const retry = $('#meeting-retry');
  const status = $('#meeting-status');
  const isMeet = Boolean(tab?.id && /^https:\/\/meet\.google\.com\/[a-z]{3}-[a-z]{4}-[a-z]{3}(?:[/?#]|$)/i.test(tab.url || ''));
  const render = state => {
    const recording = state?.status === 'recording';
    const uploadFailed = state?.status === 'upload_failed';
    const muted = Boolean(state?.muted);
    start.hidden = recording || uploadFailed;
    stop.hidden = !recording;
    mute.hidden = !recording;
    retry.hidden = !uploadFailed;
    start.disabled = !isMeet;
    start.classList?.toggle('meet-ready', isMeet && !recording && !uploadFailed);
    start.setAttribute?.('title', isMeet ? 'Gravar reunião · Pronto para gravar' : 'Gravar reunião · Abra uma reunião do Google Meet para gravar');
    if (panel) {
      panel.hidden = !(isMeet || recording || uploadFailed || Boolean(state?.message));
      panel.classList?.toggle('is-recording', recording);
      panel.classList?.toggle('is-error', uploadFailed);
    }
    status.textContent = recording ? 'Gravação em andamento.' : (state?.message || (isMeet ? 'Pronto para gravar.' : 'Abra uma reunião do Google Meet para gravar.'));
    const muteLabel = muted ? 'Ativar microfone' : 'Silenciar microfone';
    setButtonLabel(mute, muteLabel);
    mute.setAttribute?.('title', muteLabel);
    mute.setAttribute?.('aria-label', muteLabel);
    mute.classList?.toggle('is-muted', muted);
  };
  const refresh = async () => render(await chrome.runtime.sendMessage({ target: 'meeting-worker', action: 'status' }));
  start.addEventListener('click', async () => {
    setButtonBusy(start, true);
    try {
      const result = await chrome.runtime.sendMessage({ target: 'meeting-worker', action: 'start', tabId: tab.id, url: tab.url, title: tab.title });
      if (result?.error) throw new Error(result.error);
      render(result);
    } catch (error) {
      if (panel) panel.hidden = false;
      status.textContent = error.message;
      start.disabled = !isMeet;
    } finally { start.removeAttribute?.('aria-busy'); }
  });
  stop.addEventListener('click', async () => {
    setButtonBusy(stop, true);
    status.textContent = 'Finalizando gravação…';
    try { const result = await chrome.runtime.sendMessage({ target: 'meeting-worker', action: 'stop' }); render(result); }
    catch (error) { status.textContent = error.message; }
    finally { setButtonBusy(stop, false); }
  });
  mute.addEventListener('click', async () => {
    const result = await chrome.runtime.sendMessage({ target: 'meeting-worker', action: 'mute' });
    render(result);
  });
  retry.addEventListener('click', async () => {
    setButtonBusy(retry, true);
    try { render(await chrome.runtime.sendMessage({ target: 'meeting-worker', action: 'retry' })); }
    finally { setButtonBusy(retry, false); }
  });
  await refresh();
}

void initialize();

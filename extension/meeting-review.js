const id = new URL(location.href).searchParams.get('id');
const $ = selector => document.querySelector(selector);
let segments = [];
let timer;
let frames = [];
let frameImage = null;
let dragStart = null;

function frameDatabase() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open('brain-scrap-meeting-frames', 1);
    request.onupgradeneeded = () => request.result.createObjectStore('frames', { keyPath: ['sessionId', 'timestamp'] });
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

async function loadFrames() {
  const db = await frameDatabase();
  const cleanup = db.transaction('frames', 'readwrite');
  const cursor = cleanup.objectStore('frames').openCursor();
  cursor.onsuccess = () => {
    const item = cursor.result;
    if (!item) return;
    if (item.value.sessionId !== id && Date.now() - (item.value.capturedAt || 0) >= 24 * 60 * 60 * 1000) item.delete();
    item.continue();
  };
  await new Promise((resolve, reject) => {
    cleanup.oncomplete = resolve;
    cleanup.onerror = () => reject(cleanup.error);
  });
  const request = db.transaction('frames').objectStore('frames').getAll(IDBKeyRange.bound([id, 0], [id, Number.MAX_SAFE_INTEGER]));
  frames = await new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  db.close();
  const select = $('#frame-select');
  select.replaceChildren();
  for (const frame of frames) {
    const option = document.createElement('option');
    option.value = String(frame.timestamp);
    option.textContent = time(frame.timestamp);
    select.append(option);
  }
  $('#evidence').hidden = frames.length === 0;
  if (frames.length) await showFrame();
}

async function deleteFrames() {
  const db = await frameDatabase();
  const transaction = db.transaction('frames', 'readwrite');
  const store = transaction.objectStore('frames');
  store.delete(IDBKeyRange.bound([id, 0], [id, Number.MAX_SAFE_INTEGER]));
  await new Promise((resolve, reject) => {
    transaction.oncomplete = resolve;
    transaction.onerror = () => reject(transaction.error);
  });
  db.close();
  frames = [];
  $('#evidence').hidden = true;
}

async function showFrame() {
  const item = frames.find(frame => String(frame.timestamp) === $('#frame-select').value);
  if (!item) return;
  const bitmap = await createImageBitmap(item.blob);
  frameImage = bitmap;
  const canvas = $('#frame');
  canvas.width = bitmap.width;
  canvas.height = bitmap.height;
  canvas.getContext('2d').drawImage(bitmap, 0, 0);
  const crop = $('#crop');
  crop.width = 0;
  crop.height = 0;
  $('#jev').disabled = true;
}

function position(event) {
  const canvas = $('#frame');
  const rect = canvas.getBoundingClientRect();
  return {
    x: Math.max(0, Math.min(canvas.width, (event.clientX - rect.left) * canvas.width / rect.width)),
    y: Math.max(0, Math.min(canvas.height, (event.clientY - rect.top) * canvas.height / rect.height))
  };
}

$('#frame-select').addEventListener('change', () => { void showFrame(); });
$('#frame').addEventListener('pointerdown', event => {
  dragStart = position(event);
  event.currentTarget.setPointerCapture(event.pointerId);
});
$('#frame').addEventListener('pointerup', event => {
  if (!dragStart || !frameImage) return;
  const end = position(event);
  const x = Math.floor(Math.min(dragStart.x, end.x));
  const y = Math.floor(Math.min(dragStart.y, end.y));
  const width = Math.floor(Math.abs(end.x - dragStart.x));
  const height = Math.floor(Math.abs(end.y - dragStart.y));
  dragStart = null;
  if (width < 5 || height < 5) return;
  const crop = $('#crop');
  crop.width = width;
  crop.height = height;
  crop.getContext('2d').drawImage(frameImage, x, y, width, height, 0, 0, width, height);
  $('#jev').disabled = false;
});
$('#jev').addEventListener('click', async () => {
  const candidates = $('#candidates').value.split(',').map(value => value.trim()).filter(Boolean);
  if (!candidates.length) { $('#evidence-status').textContent = 'Informe os candidatos já identificados.'; return; }
  const button = $('#jev');
  button.disabled = true;
  try {
    const image = $('#crop').toDataURL('image/png').split(',')[1];
    const response = await fetch(`${await baseUrl()}/api/meeting-jev/evidence`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: id, timestamp: Number($('#frame-select').value), candidates, image_base64: image })
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(body.detail || `Erro ${response.status}`);
    const url = new URL(body.review_url, await baseUrl());
    if (url.origin !== new URL(await baseUrl()).origin) throw new Error('Endereço de revisão inválido.');
    await chrome.tabs.create({ url: url.href });
    $('#evidence-status').textContent = 'Confira o recorte e confirme o envio na página aberta.';
  } catch (error) { $('#evidence-status').textContent = error.message; }
  finally { button.disabled = false; }
});

async function baseUrl() {
  const { backendUrl = 'http://127.0.0.1:18765' } = await chrome.storage.local.get({ backendUrl: 'http://127.0.0.1:18765' });
  return String(backendUrl).replace(/\/+$/, '');
}

async function request(path, options) {
  const response = await fetch(`${await baseUrl()}/api/meetings/${encodeURIComponent(id)}${path}`, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.detail || `Erro ${response.status}`);
  return body;
}

function time(seconds) {
  const value = Math.max(0, Math.floor(Number(seconds) || 0));
  return `${Math.floor(value / 60)}:${String(value % 60).padStart(2, '0')}`;
}

function renderSegments() {
  const speakers = $('#speakers');
  const list = $('#segments');
  speakers.replaceChildren();
  list.replaceChildren();
  const labels = [...new Set(segments.map(segment => segment.speaker || 'Inconclusivo'))];
  for (const label of labels) {
    const row = document.createElement('label');
    row.textContent = label;
    const input = document.createElement('input');
    input.value = label;
    input.setAttribute('aria-label', `Nome para ${label}`);
    input.addEventListener('change', () => {
      const name = input.value.trim() || label;
      for (const segment of segments) if ((segment.speaker || 'Inconclusivo') === label) segment.speaker = name;
      renderSegments();
    });
    row.append(input);
    speakers.append(row);
  }
  for (const segment of segments) {
    const article = document.createElement('article');
    const heading = document.createElement('strong');
    heading.textContent = `${time(segment.start)}–${time(segment.end)} · ${segment.speaker || 'Inconclusivo'}`;
    const text = document.createElement('p');
    text.textContent = segment.text || '';
    article.append(heading, text);
    list.append(article);
  }
}

async function refresh() {
  clearTimeout(timer);
  try {
    const meeting = await request('');
    $('#title').textContent = meeting.title || 'Reunião';
    $('#save').hidden = meeting.status !== 'review' || !meeting.segments?.length;
    $('#retry').hidden = meeting.status !== 'failed';
    $('#discard').hidden = !['review', 'failed'].includes(meeting.status);
    $('#open').hidden = !meeting.deep_link || !meeting.deep_link.startsWith('obsidian://');
    if (!$('#open').hidden) $('#open').href = meeting.deep_link;
    if (meeting.status === 'review') {
      segments = meeting.segments || [];
      renderSegments();
      $('#status').textContent = segments.length ? 'Revise os nomes antes de salvar.' : 'Nenhuma fala foi detectada.';
    } else if (meeting.status === 'failed') {
      $('#status').textContent = meeting.error || 'O processamento falhou.';
    } else if (meeting.status === 'saved') {
      $('#status').textContent = 'Nota salva no Obsidian.';
      await deleteFrames();
    } else if (meeting.status === 'discarded') {
      $('#status').textContent = 'Reunião descartada.';
      $('#segments').replaceChildren();
      $('#speakers').replaceChildren();
      await deleteFrames();
    } else {
      $('#status').textContent = 'Transcrição pela OpenAI em andamento…';
      timer = setTimeout(refresh, 2500);
    }
  } catch (error) {
    $('#status').textContent = error.message;
  }
}

$('#save').addEventListener('click', async () => {
  $('#save').disabled = true;
  try {
    await request('/save', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ segments }) });
    await refresh();
  } catch (error) { $('#status').textContent = error.message; }
  finally { $('#save').disabled = false; }
});
$('#retry').addEventListener('click', async () => {
  $('#retry').disabled = true;
  try { await request('/retry', { method: 'POST' }); await refresh(); }
  catch (error) { $('#status').textContent = error.message; }
  finally { $('#retry').disabled = false; }
});
$('#discard').addEventListener('click', async () => {
  if (!confirm('Descartar os dados locais desta reunião?')) return;
  $('#discard').disabled = true;
  try {
    await request('/discard', { method: 'POST' });
    await deleteFrames();
    await refresh();
  } catch (error) { $('#status').textContent = error.message; }
  finally { $('#discard').disabled = false; }
});
if (id) { void loadFrames().catch(() => {}).then(refresh); }
else $('#status').textContent = 'Identificador da reunião ausente.';

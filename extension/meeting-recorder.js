let state = { status: 'idle' };
let streams = [];
let recorders = [];
let parts = [];
let monitor = null;
let stopping = null;
let pendingSession = null;
let frameTimer = null;
let frameVideo = null;
let frameClock = 0;

function frameDatabase() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open('brain-scrap-meeting-frames', 1);
    request.onupgradeneeded = () => request.result.createObjectStore('frames', { keyPath: ['sessionId', 'timestamp'] });
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

async function captureFrame(sessionId) {
  if (!frameVideo?.videoWidth || state.status !== 'recording') return;
  const timestamp = Math.round((performance.now() - frameClock) / 1000);
  const canvas = document.createElement('canvas');
  const scale = Math.min(1, 1280 / frameVideo.videoWidth);
  canvas.width = Math.round(frameVideo.videoWidth * scale);
  canvas.height = Math.round(frameVideo.videoHeight * scale);
  canvas.getContext('2d').drawImage(frameVideo, 0, 0, canvas.width, canvas.height);
  const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.65));
  if (!blob || state.status !== 'recording' || state.sessionId !== sessionId) return;
  const db = await frameDatabase();
  const transaction = db.transaction('frames', 'readwrite');
  const store = transaction.objectStore('frames');
  store.put({ sessionId, timestamp, blob, capturedAt: Date.now() });
  const cursor = store.openCursor();
  cursor.onsuccess = () => {
    const item = cursor.result;
    if (!item) return;
    if (item.value.sessionId !== sessionId && Date.now() - (item.value.capturedAt || 0) >= 24 * 60 * 60 * 1000) item.delete();
    item.continue();
  };
  transaction.oncomplete = () => db.close();
  transaction.onerror = () => db.close();
}

function currentState() {
  return { ...state };
}

function releaseStreams() {
  clearInterval(frameTimer);
  frameTimer = null;
  if (frameVideo) { frameVideo.pause(); frameVideo.srcObject = null; }
  frameVideo = null;
  for (const stream of streams) for (const track of stream.getTracks()) track.stop();
  streams = [];
  if (monitor) void monitor.close();
  monitor = null;
}

async function start(message) {
  if (state.status !== 'idle') return currentState();
  state = { status: 'starting' };
  try {
    const tabStream = await navigator.mediaDevices.getUserMedia({
      audio: { mandatory: { chromeMediaSource: 'tab', chromeMediaSourceId: message.streamId } },
      video: { mandatory: { chromeMediaSource: 'tab', chromeMediaSourceId: message.streamId } }
    });
    streams.push(tabStream);
    const micStream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
    streams.push(micStream);
    monitor = new AudioContext();
    monitor.createMediaStreamSource(tabStream).connect(monitor.destination);
    parts = [[], []];
    recorders = [new MediaStream(tabStream.getAudioTracks()), micStream].map((stream, index) => {
      const recorder = new MediaRecorder(stream, { mimeType: 'audio/webm' });
      recorder.addEventListener('dataavailable', event => {
        if (event.data.size) parts[index].push(event.data);
      });
      return recorder;
    });
    state = {
      status: 'recording', muted: false, tabId: message.tabId, url: message.url,
      title: message.title, base: message.base, sessionId: crypto.randomUUID(),
      tabOffset: 0, micOffset: 0
    };
    frameVideo = document.createElement('video');
    frameVideo.muted = true;
    frameVideo.srcObject = tabStream;
    await frameVideo.play();
    frameClock = performance.now();
    frameTimer = setInterval(() => { void captureFrame(state.sessionId).catch(() => {}); }, 10000);
    for (const stream of streams) {
      stream.getAudioTracks()[0].addEventListener('ended', () => {
        if (state.status === 'recording') {
          state.message = 'Uma faixa foi interrompida. A gravação parcial será enviada.';
          void stop();
        }
      });
    }
    for (const [index, recorder] of recorders.entries()) {
      const offset = (performance.now() - frameClock) / 1000;
      if (index === 0) state.tabOffset = offset;
      else state.micOffset = offset;
      recorder.start(1000);
    }
    return currentState();
  } catch (error) {
    releaseStreams();
    state = { status: 'idle', error: 'Não foi possível acessar o áudio da aba ou o microfone. Verifique as permissões.', message: String(error.message || error) };
    return currentState();
  }
}

async function stop() {
  if (stopping) return stopping;
  if (state.status !== 'recording') return currentState();
  const session = { ...state };
  state.status = 'stopping';
  stopping = (async () => {
    await Promise.all(recorders.map(recorder => new Promise(resolve => {
      if (recorder.state === 'inactive') return resolve();
      recorder.addEventListener('stop', resolve, { once: true });
      recorder.stop();
    })));
    releaseStreams();
    pendingSession = session;
    return upload();
  })();
  try { return await stopping; } finally { stopping = null; }
}

async function upload() {
    const form = new FormData();
    form.append('session_id', pendingSession.sessionId);
    form.append('title', pendingSession.title);
    form.append('tab_offset', String(pendingSession.tabOffset));
    form.append('mic_offset', String(pendingSession.micOffset));
    form.append('tab_audio', new Blob(parts[0], { type: 'audio/webm' }), 'tab.webm');
    form.append('mic_audio', new Blob(parts[1], { type: 'audio/webm' }), 'microphone.webm');
    try {
      const response = await fetch(`${pendingSession.base}/api/meetings/upload`, { method: 'POST', body: form });
      if (!response.ok) throw new Error((await response.json().catch(() => ({}))).detail || `Erro ${response.status}`);
      const meeting = await response.json();
      if (meeting.id && meeting.id !== pendingSession.sessionId) {
        throw new Error('O servidor retornou um identificador diferente para a reunião.');
      }
      const meetingId = pendingSession.sessionId;
      parts = [];
      pendingSession = null;
      state = { status: 'idle', message: 'Gravação enviada para processamento pela OpenAI.' };
      void chrome.runtime.sendMessage({ target: 'meeting-worker', action: 'open-review', id: meetingId });
    } catch (error) {
      state = { status: 'upload_failed', message: `A gravação permanece nesta sessão do navegador. Falha ao enviar: ${error.message}` };
    }
    return currentState();
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.target !== 'meeting-recorder') return;
  let result;
  if (message.action === 'status') result = Promise.resolve(currentState());
  else if (message.action === 'start') result = start(message);
  else if (message.action === 'stop') result = stop();
  else if (message.action === 'retry' && state.status === 'upload_failed' && pendingSession) result = upload();
  else if (message.action === 'mute') {
    const track = streams[1]?.getAudioTracks()[0];
    if (track) { track.enabled = !track.enabled; state.muted = !track.enabled; }
    result = Promise.resolve(currentState());
  } else return;
  result.then(sendResponse, error => sendResponse({ error: error.message }));
  return true;
});

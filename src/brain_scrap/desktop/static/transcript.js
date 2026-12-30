'use strict';
const $ = selector => document.querySelector(selector);
const subtitleTypes = ['srt', 'vtt'];
const mediaTypes = ['mp3', 'mp4', 'm4a', 'wav', 'ogg', 'webm', 'mkv', 'mov', 'flac', 'aac'];
let byFile = false;
let selected = null;
let busy = false;
let provider = '';
let providerError = 'Verificando o provedor de transcrição…';

function notice(message = '', state = '') {
  $('#status').textContent = message;
  $('#status').dataset.state = state;
}

function extension() {
  return selected?.name.split('.').pop().toLowerCase();
}

function sync() {
  for (const id of ['#url', '#file', '#by-url', '#by-file', '#get', '#fresh', '#clear']) $(id).disabled = busy;
  $('#by-url').setAttribute('aria-pressed', String(!byFile));
  $('#by-file').setAttribute('aria-pressed', String(byFile));
  $('#file-panel').hidden = !byFile;
  $('#link-form').hidden = byFile;
  $('#audio-panel').hidden = byFile && subtitleTypes.includes(extension());
  $('#audio').disabled = busy || !provider || (byFile ? !selected : !$('#url').value.trim());
  const source = byFile ? 'o áudio' : 'o link ou o áudio';
  $('#provider').textContent = !provider ? providerError : provider === 'faster-whisper'
    ? 'O Faster Whisper processa o áudio neste computador.'
    : 'Ao transcrever, ' + source + ' será enviado ao ' + provider + '. A API pode gerar custos.';
}

async function loadProvider() {
  try {
    const response = await fetch('/api/settings', {cache: 'no-store'});
    if (!response.ok) throw new Error();
    const {settings, secret_status: keys, hotkey_status: hotkeys} = await response.json();
    const shortcut = settings.desktop.transcript_hotkey;
    if (hotkeys?.[shortcut] === 'registered' && !settings.hotkeys.some(k => k.toLowerCase() === shortcut.toLowerCase())) {
      $('#shortcut').hidden = false;
      $('#shortcut').textContent = shortcut;
    }
    const name = settings.transcription.provider;
    if (name === 'faster-whisper') provider = name;
    else if (name === 'gemini' && keys.GEMINI_API_KEY.configured) provider = 'Gemini';
    else if (['openai', 'gemini'].includes(name) && keys.OPENAI_API_KEY.configured) {
      provider = 'OpenAI (' + (name === 'openai' ? settings.transcription.model : 'gpt-transcribe') + ')';
    }
    else if (name === 'groq' && keys.GROQ_API_KEY.configured) provider = 'Groq';
    else providerError = 'Configure a chave do provedor de transcrição no painel para usar o áudio.';
  } catch {
    providerError = 'Não consegui verificar a configuração de áudio. Confira se o Brain-Scrap está ativo.';
  }
  sync();
}

function resetResult() {
  $('#text').value = '';
  $('#result').hidden = true;
  notice();
}

function switchSource(file) {
  if (busy) return;
  if (byFile !== file) resetResult();
  byFile = file;
  sync();
  if (!byFile) $('#url').focus();
}

function chooseFile(file) {
  if (busy || !file) return;
  switchSource(true);
  resetResult();
  selected = file;
  const isSubtitle = subtitleTypes.includes(extension());
  let error;
  if (!isSubtitle && !mediaTypes.includes(extension())) error = 'Escolha um arquivo de vídeo, áudio, SRT ou VTT compatível.';
  else if (!file.size) error = 'O arquivo está vazio.';
  else if (file.size > (isSubtitle ? 5 : 1024) * 1024 * 1024) error = 'O arquivo excede o limite de tamanho.';
  if (error) {
    notice(error, 'error');
    selected = null;
  }
  $('#file-name').textContent = selected?.name || 'Escolher arquivo ou arrastar para cá';
  sync();
  if (selected && isSubtitle) void requestTranscript('captions');
}

async function requestTranscript(mode) {
  if (busy || (byFile ? !selected : !$('#link-form').reportValidity())) return;
  if (mode === 'audio' && !provider) return;
  const url = $('#url').value.trim();
  const options = {method: 'POST', cache: 'no-store'};
  let path = '/api/transcript';
  if (byFile) {
    path += '/file?' + new URLSearchParams({extension: extension(), mode});
    options.body = selected;
  } else {
    options.headers = {'Content-Type': 'application/json'};
    options.body = JSON.stringify({url, mode});
  }
  busy = true;
  sync();
  notice(mode === 'audio' ? 'Transcrevendo o áudio. Mantenha esta aba aberta…' :
    byFile ? 'Lendo legendas…' : mode === 'quick' ? 'Procurando texto salvo e legendas…' : 'Buscando legendas no YouTube…', 'busy');
  try {
    const response = await fetch(path, options);
    const data = await response.json();
    if (!response.ok) {
      const message = typeof data.detail === 'string' ? data.detail : 'Não consegui obter a transcrição.';
      notice(message + ($('#result').hidden ? '' : ' O texto anterior foi mantido.'), 'error');
      return;
    }
    const origins = {obsidian:'Nota do Obsidian', captions:'Legendas do YouTube', audio:'Áudio transcrito', subtitle_file:'Arquivo de legenda'};
    const words = data.text.trim().split(/\s+/).length;
    $('#text').value = data.text;
    $('#text').scrollTop = 0;
    $('#origin').textContent = [origins[data.source], data.provider_used, words.toLocaleString('pt-BR') + (words === 1 ? ' palavra' : ' palavras')].filter(Boolean).join(' · ');
    $('#fresh').hidden = data.source !== 'obsidian' || !/youtu(?:be\.com|\.be)\//i.test(url);
    $('#result').hidden = false;
    notice('Transcrição disponível.');
  } catch {
    notice('Não consegui acessar a API local. Confira se o Brain-Scrap está em execução.', 'error');
  } finally {
    busy = false;
    sync();
  }
}

$('#by-url').onclick = () => switchSource(false);
$('#by-file').onclick = () => switchSource(true);
$('#url').oninput = () => { resetResult(); sync(); };
$('#link-form').onsubmit = event => { event.preventDefault(); void requestTranscript('quick'); };
$('#audio').onclick = () => void requestTranscript('audio');
$('#fresh').onclick = () => void requestTranscript('captions');
$('#file').onchange = event => {
  const file = event.target.files[0];
  event.target.value = '';
  chooseFile(file);
};
document.addEventListener('dragover', event => {
  if (event.dataTransfer.types.includes('Files')) {
    event.preventDefault();
    if (!busy) $('#drop').classList.add('drag');
  }
});
document.addEventListener('dragleave', () => $('#drop').classList.remove('drag'));
document.addEventListener('drop', event => {
  if (!event.dataTransfer.files.length) return;
  event.preventDefault();
  $('#drop').classList.remove('drag');
  chooseFile(event.dataTransfer.files[0]);
});
$('#copy').onclick = async () => {
  try {
    await navigator.clipboard.writeText($('#text').value);
    notice('Texto copiado.');
  } catch {
    $('#text').select();
    notice('Texto selecionado. Pressione Ctrl+C para copiar.');
  }
};
$('#download').onclick = () => {
  const link = document.createElement('a');
  link.download = 'transcricao.txt';
  link.href = URL.createObjectURL(new Blob([$('#text').value], {type:'text/plain;charset=utf-8'}));
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
};
$('#clear').onclick = () => {
  if (busy) return;
  resetResult();
  selected = null;
  $('#url').value = '';
  $('#file-name').textContent = 'Escolher arquivo ou arrastar para cá';
  sync();
  $(byFile ? '#file' : '#url').focus();
};

// A shortcut can start a lookup only. Audio always requires a separate click.
const initial = new URLSearchParams(location.hash.slice(1)).get('url');
if (location.hash) history.replaceState(null, '', location.pathname);
void loadProvider();
if (initial) {
  $('#url').value = initial;
  void requestTranscript('quick');
} else $('#url').focus();

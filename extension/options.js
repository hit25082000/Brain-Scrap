const DEFAULT_BACKEND = 'http://127.0.0.1:18765';
const SECRET_NAMES = ['APIFY_TOKEN', 'OPENAI_API_KEY', 'GEMINI_API_KEY', 'GROQ_API_KEY', 'OPENROUTER_API_KEY', 'WEBHOOK_TOKEN', 'TYPESAFE_API_KEY'];
const $ = selector => document.querySelector(selector);
let settings = null;

async function baseUrl() {
  const { backendUrl = DEFAULT_BACKEND } = await chrome.storage.local.get({ backendUrl: DEFAULT_BACKEND });
  return String(backendUrl || DEFAULT_BACKEND).replace(/\/+$/, '');
}

function validBackend(value) {
  try { const url = new URL(value); return url.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(url.hostname); }
  catch { return false; }
}

function setConnection(online) {
  const node = $('#connection'); node.className = `connection ${online ? 'online' : 'offline'}`;
  node.innerHTML = `<i></i>${online ? 'Online' : 'Offline'}`;
}

function setNotice(message, error = false) {
  const node = $('#notice'); node.textContent = message; node.classList.toggle('error', error);
}

function setField(name, value) {
  const field = document.querySelector(`[name="${CSS.escape(name)}"]`);
  if (!field) return;
  if (field.type === 'checkbox') field.checked = Boolean(value);
  else field.value = value ?? '';
}

function getField(settingsObject, name) {
  return name.split('.').reduce((object, key) => object?.[key], settingsObject);
}

const fieldNames = [
  'obsidian.vault_path','obsidian.target_folder','obsidian.default_category','obsidian.duplicate_policy',
  'obsidian.auto_organize_categories','obsidian.allow_new_categories',
  'apify.enabled','apify.x_actor','apify.youtube_actor','apify.web_actor','apify.use_for_youtube','apify.fallback_without_apify',
  'transcription.provider','transcription.model','transcription.mode',
  'formatter.provider','formatter.model','formatter.output_language','formatter.include_wikilinks'
];

function fillSettings(data) {
  settings = data;
  for (const name of fieldNames) setField(name, getField(data, name));
}

function collectSettings() {
  const next = structuredClone(settings || {});
  for (const name of fieldNames) {
    let target = next;
    const parts = name.split('.');
    for (const part of parts.slice(0, -1)) target = target[part] ||= {};
    const field = document.querySelector(`[name="${CSS.escape(name)}"]`);
    target[parts.at(-1)] = field.type === 'checkbox' ? field.checked : field.value.trim();
  }
  return next;
}

async function loadKeyStatus(status = {}) {
  const list = $('#keys-list'); list.replaceChildren();
  for (const name of SECRET_NAMES) {
    const row = document.createElement('div'); row.className = 'key-row';
    const label = document.createElement('div');
    const title = document.createElement('div'); title.className = 'key-name'; title.textContent = name; label.append(title);
    const configured = Boolean(status[name]?.configured);
    const detail = document.createElement('span'); detail.className = `key-status ${configured ? 'configured' : ''}`;
    detail.textContent = configured ? `Configured${status[name]?.source === 'dpapi' ? ' · encrypted on this device' : ' · environment'}` : 'Not configured'; label.append(detail);
    const controls = document.createElement('div'); controls.className = 'key-controls';
    const input = document.createElement('input'); input.type = 'password'; input.autocomplete = 'new-password'; input.placeholder = 'Enter a new key'; input.setAttribute('aria-label', `New value for ${name}`);
    const save = document.createElement('button'); save.type = 'button'; save.className = 'button secondary save-key'; save.textContent = 'Save key';
    save.addEventListener('click', async () => {
      if (!input.value) { setNotice(`Enter a value for ${name} before saving.`, true); input.focus(); return; }
      save.disabled = true;
      try {
        const response = await fetch(`${await baseUrl()}/api/secrets`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name, value: input.value }) });
        if (!response.ok) throw new Error('The key could not be saved.');
        const result = await response.json(); input.value = '';
        await loadKeyStatus(result.secret_status || {}); setNotice(`${name} saved securely.`);
      } catch (error) { setNotice(error.message || 'The key could not be saved.', true); }
      finally { save.disabled = false; }
    });
    const clear = document.createElement('button'); clear.type = 'button'; clear.className = 'button clear-key'; clear.textContent = 'Clear'; clear.disabled = !configured;
    clear.setAttribute('aria-label', `Clear ${name}`);
    clear.addEventListener('click', async () => {
      if (!confirm('Remove this saved key from the computer?')) return;
      clear.disabled = true;
      try {
        const response = await fetch(`${await baseUrl()}/api/secrets/${encodeURIComponent(name)}`, { method: 'DELETE' });
        if (!response.ok) throw new Error('The key could not be cleared.');
        const result = await response.json(); await loadKeyStatus(result.secret_status || {}); setNotice(`${name} cleared from local storage.`);
      } catch (error) { setNotice(error.message || 'The key could not be cleared.', true); clear.disabled = false; }
    });
    controls.append(input, save, clear); row.append(label, controls); list.append(row);
  }
}

async function loadAll() {
  $('#backend-url').value = await baseUrl();
  try {
    const response = await fetch(`${await baseUrl()}/api/settings`);
    if (!response.ok) throw new Error('Settings are unavailable.');
    const data = await response.json(); fillSettings(data.settings || {}); await loadKeyStatus(data.secret_status || {}); setConnection(true);
  } catch {
    setConnection(false);
    $('#keys-list').replaceChildren(); const message = document.createElement('p'); message.className = 'loading'; message.textContent = 'Start the Brain-Scrap desktop app to load settings and key status.'; $('#keys-list').append(message);
  }
}

$('#save-backend').addEventListener('click', async () => {
  const value = $('#backend-url').value.trim().replace(/\/+$/, '');
  if (!validBackend(value)) { setNotice('Use a local URL on 127.0.0.1 or localhost.', true); return; }
  await chrome.storage.local.set({ backendUrl: value }); setNotice('Local app URL saved.'); await loadAll();
});

$('#settings-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (!settings) { setNotice('Connect to the Brain-Scrap desktop app before saving.', true); return; }
  const button = event.submitter; button.disabled = true; setNotice('Saving settings…');
  try {
    const response = await fetch(`${await baseUrl()}/api/settings`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(collectSettings()) });
    if (!response.ok) throw new Error('Settings could not be saved.');
    const data = await response.json(); fillSettings(data.settings || {}); await loadKeyStatus(data.secret_status || {}); setConnection(true); setNotice('Settings saved on this device.');
  } catch (error) { setNotice(error.message || 'Settings could not be saved.', true); setConnection(false); }
  finally { button.disabled = false; }
});

$('#test-setup').addEventListener('click', async event => {
  const button = event.currentTarget; button.disabled = true; button.textContent = 'Checking…';
  try {
    const response = await fetch(`${await baseUrl()}/api/test-connections`, { method: 'POST' });
    if (!response.ok) throw new Error('One or more connections could not be checked. Review the local app for details.');
    await response.json(); setConnection(true);
    setNotice('Connection test completed. Review the local app for provider details.');
  } catch (error) { setConnection(false); setNotice(error.message || 'Connection test could not reach the local app.', true); }
  finally { button.disabled = false; button.textContent = 'Test Setup'; }
});

void loadAll();

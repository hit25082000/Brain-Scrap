const DEFAULT_BACKEND = 'http://127.0.0.1:18765';
const ICON = 'icons/icon48.png';

async function backendUrl() {
  const saved = await chrome.storage.local.get({ backendUrl: DEFAULT_BACKEND });
  return String(saved.backendUrl || DEFAULT_BACKEND).replace(/\/+$/, '');
}

function validWebUrl(value) {
  try {
    const url = new URL(value);
    return url.protocol === 'http:' || url.protocol === 'https:';
  } catch {
    return false;
  }
}

const notificationLinks = new Map();
function notify(title, message, deepLink) {
  chrome.notifications.create({
    type: 'basic', iconUrl: ICON, title, message, priority: 1,
    ...(deepLink ? { buttons: [{ title: 'Open in Obsidian' }] } : {})
  }, id => { if (deepLink && id) notificationLinks.set(id, deepLink); });
}
chrome.notifications.onButtonClicked.addListener((id, buttonIndex) => {
  const link = notificationLinks.get(id);
  if (buttonIndex === 0 && link?.startsWith('obsidian://')) void chrome.tabs.create({ url: link });
  notificationLinks.delete(id);
});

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

async function sendCapture(base, url) {
  const request = () => fetch(`${base}/api/capture`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ url, trigger: 'extension' })
  });
  try {
    return await request();
  } catch (error) {
    if (!(error instanceof TypeError)) throw error;
    await ensureBackendRunning();
    return request();
  }
}

async function captureUrl(url) {
  if (!validWebUrl(url)) {
    await chrome.action.setBadgeText({ text: 'ERR' });
    await chrome.action.setBadgeBackgroundColor({ color: '#a63c4d' });
    notify('Brain-Scrap could not capture this', 'Only http and https links can be saved.');
    return;
  }

  await chrome.action.setBadgeText({ text: '...' });
  await chrome.action.setBadgeBackgroundColor({ color: '#7253b5' });
  notify('Brain-Scrap is capturing', 'The source is being added to your local inbox.');
  try {
    const base = await backendUrl();
    const response = await sendCapture(base, url);
    if (!response.ok) throw new Error(`Capture request failed (${response.status}).`);
    const created = await response.json();
    await chrome.action.setBadgeText({ text: '...' });
    const deadline = Date.now() + 45000;
    let result = null;
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 1500));
      const jobsResponse = await fetch(`${base}/api/jobs`);
      if (!jobsResponse.ok) break;
      const jobs = await jobsResponse.json();
      result = Array.isArray(jobs) ? jobs.find(job => job.id === created.id) : null;
      if (result?.status === 'completed' || result?.status === 'failed' || result?.status === 'cancelled') break;
    }
    if (result?.status === 'completed') {
      await chrome.action.setBadgeText({ text: 'OK' });
      await chrome.action.setBadgeBackgroundColor({ color: '#397953' });
      const duplicate = result.stage_message === 'duplicate_skipped';
      const label = duplicate ? 'Already saved (duplicate skipped)' : result.stage_message === 'instagram_audio_unavailable' ? 'Caption saved; reel audio could not be transcribed.' : result.stage_message === 'partial_content' ? 'Partial content saved; check the original source.' : ([result.category, result.title].filter(Boolean).join(' · ') || 'Your note is ready.');
      notify(duplicate ? 'Already saved (duplicate skipped)' : 'Saved to Brain-Scrap', label, result.deep_link);
    } else if (result?.status === 'failed' || result?.status === 'cancelled') {
      throw new Error(result.error || 'The capture could not be completed.');
    } else {
      await chrome.action.setBadgeText({ text: 'OK' });
      await chrome.action.setBadgeBackgroundColor({ color: '#397953' });
      notify('Added to Brain-Scrap', 'Capture is still processing. Check Recent Captures for its status.');
    }
  } catch (error) {
    await chrome.action.setBadgeText({ text: 'ERR' });
    await chrome.action.setBadgeBackgroundColor({ color: '#a63c4d' });
    const message = error instanceof TypeError ? 'Start the Brain-Scrap desktop app and try again.' : String(error?.message || 'The local app could not save this source.');
    notify('Brain-Scrap capture failed', message.slice(0, 180));
  }
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({ id: 'capture-page', title: 'Save Page to Brain-Scrap', contexts: ['page'] });
    chrome.contextMenus.create({ id: 'capture-link', title: 'Save Link to Brain-Scrap', contexts: ['link'] });
  });
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  const target = info.menuItemId === 'capture-link' ? info.linkUrl : (tab?.url || info.pageUrl);
  void captureUrl(target);
});

chrome.commands.onCommand.addListener(async command => {
  if (command !== 'capture-active-tab') return;
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  void captureUrl(tab?.url);
});

let meetingStarting = false;
async function meetingDocumentExists() {
  const contexts = await chrome.runtime.getContexts({
    contextTypes: ['OFFSCREEN_DOCUMENT'],
    documentUrls: [chrome.runtime.getURL('meeting-recorder.html')]
  });
  return contexts.length > 0;
}

async function meetingState() {
  if (!(await meetingDocumentExists())) return { status: 'idle' };
  return chrome.runtime.sendMessage({ target: 'meeting-recorder', action: 'status' });
}

async function handleMeetingMessage(message) {
  if (message.action === 'status') return meetingState();
  if (message.action === 'start') {
    if (meetingStarting || (await meetingState()).status === 'recording') return meetingState();
    const tab = await chrome.tabs.get(message.tabId);
    if (!/^https:\/\/meet\.google\.com\/[a-z]{3}-[a-z]{4}-[a-z]{3}(?:[/?#]|$)/i.test(tab.url || '')) {
      throw new Error('Abra uma reunião do Google Meet para gravar.');
    }
    meetingStarting = true;
    try {
      const base = await backendUrl();
      const ready = await fetch(`${base}/api/meetings/preflight`);
      const preflight = await ready.json().catch(() => ({}));
      if (!ready.ok || !preflight.ok) {
        throw new Error(preflight.detail || `Configure os requisitos antes de gravar: ${(preflight.missing || []).join(', ')}`);
      }
      if (!(await meetingDocumentExists())) {
        await chrome.offscreen.createDocument({
          url: 'meeting-recorder.html',
          reasons: ['USER_MEDIA'],
          justification: 'Gravar as faixas de áudio da reunião e do microfone.'
        });
      }
      const streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tab.id });
      const result = await chrome.runtime.sendMessage({
        target: 'meeting-recorder', action: 'start', streamId, tabId: tab.id,
        url: tab.url, title: tab.title || 'Reunião', base
      });
      if (result.error) throw new Error(result.error);
      await chrome.action.setBadgeBackgroundColor({ color: '#b42318' });
      await chrome.action.setBadgeText({ text: 'REC' });
      return result;
    } finally {
      meetingStarting = false;
    }
  }
  if (!(await meetingDocumentExists())) return { status: 'idle' };
  if (message.action === 'open-review') {
    await chrome.action.setBadgeText({ text: '' });
    await chrome.tabs.create({ url: chrome.runtime.getURL(`meeting-review.html?id=${encodeURIComponent(message.id)}`) });
    return { status: 'idle' };
  }
  const result = await chrome.runtime.sendMessage({ target: 'meeting-recorder', action: message.action });
  if (message.action === 'stop') await chrome.action.setBadgeText({ text: '' });
  return result;
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.target !== 'meeting-worker') return;
  handleMeetingMessage(message).then(sendResponse, error => sendResponse({ status: 'idle', error: error.message, message: error.message }));
  return true;
});

async function stopIfMeetingLeft(tabId, url) {
  const state = await meetingState();
  if (state.status !== 'recording' || state.tabId !== tabId) return;
  if (!url || url.split(/[?#]/)[0] !== state.url.split(/[?#]/)[0]) {
    await handleMeetingMessage({ action: 'stop' });
    notify('Gravação encerrada', 'A aba da reunião foi fechada ou navegou para outra página.');
  }
}
chrome.tabs.onRemoved.addListener(tabId => { void stopIfMeetingLeft(tabId, null); });
chrome.tabs.onUpdated.addListener((tabId, change) => {
  if (change.url) void stopIfMeetingLeft(tabId, change.url);
});

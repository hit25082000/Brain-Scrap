import json
import base64
import hashlib
import io
import struct
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from brain_scrap.desktop.server import create_app, SettingsStore
from brain_scrap.db import JobStore
from brain_scrap.secrets import SecretStore


ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "extension"


def test_manifest_v3_assets_permissions_and_entrypoints():
    manifest = json.loads((EXTENSION / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["manifest_version"] == 3
    assert manifest["name"] == "Brain-Scrap Community"
    assert {"activeTab", "scripting", "tabs", "contextMenus", "storage", "notifications", "nativeMessaging"}.issubset(manifest["permissions"])
    assert "key" not in manifest
    assert manifest["host_permissions"] == ["http://127.0.0.1:18765/*", "http://localhost:18765/*"]
    assert manifest["action"]["default_popup"] == "popup.html"
    assert manifest["options_ui"] == {"page": "options.html", "open_in_tab": True}
    assert manifest["background"]["service_worker"] == "background.js"
    assert "capture-active-tab" in manifest["commands"]
    assert manifest["commands"]["capture-active-tab"]["suggested_key"]["default"] == "Alt+Shift+S"

    required = [
        "background.js", "popup.html", "popup.css", "popup.js",
        "options.html", "options.css", "options.js",
        "icons/icon16.png", "icons/icon32.png", "icons/icon48.png", "icons/icon128.png",
    ]
    for relative in required:
        assert (EXTENSION / relative).is_file(), f"Missing extension asset: {relative}"
    for size in ("16", "32", "48", "128"):
        assert manifest["icons"][size] == f"icons/icon{size}.png"


def test_native_host_protocol_framing():
    from brain_scrap.desktop.native_host import read_message, write_message
    message = {"action": "launch", "label": "café"}
    payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
    assert read_message(io.BytesIO(struct.pack("<I", len(payload)) + payload)) == message
    outgoing = io.BytesIO()
    write_message(message, outgoing)
    framed = outgoing.getvalue()
    (length,) = struct.unpack("<I", framed[:4])
    assert length == len(framed[4:])
    assert json.loads(framed[4:].decode("utf-8")) == message


class _NativeRegistry:
    HKEY_CURRENT_USER = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self): self.values = {}
    def CreateKeyEx(self, root, path, reserved, access): self.current = path; return self
    def OpenKey(self, root, path, reserved, access): self.current = path; return self
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def SetValueEx(self, key, name, reserved, kind, value): self.values[key.current] = value
    def DeleteValue(self, key, name):
        if key.current not in self.values: raise FileNotFoundError
        del self.values[key.current]


def test_native_host_manifest_and_install(tmp_path):
    from brain_scrap.desktop.native_host import HOST_NAME, REGISTRY_PATHS, build_native_host_manifest, install_native_host
    extension_id = "abcdefghijklmnopabcdefghijklmnop"
    command = tmp_path / "host.bat"
    assert build_native_host_manifest(extension_id, command)["allowed_origins"] == [f"chrome-extension://{extension_id}/"]
    registry = _NativeRegistry()
    paths = install_native_host(tmp_path / "data", extension_id, tmp_path / "project", registry)
    manifest = json.loads(paths["manifest"].read_text(encoding="utf-8"))
    assert paths["batch"].is_file()
    assert manifest["name"] == HOST_NAME
    assert manifest["type"] == "stdio"
    assert manifest["allowed_origins"] == [f"chrome-extension://{extension_id}/"]
    assert manifest["path"] == str(paths["batch"].resolve())
    assert set(registry.values) == set(REGISTRY_PATHS)
    assert set(registry.values.values()) == {str(paths["manifest"].resolve())}


def test_ensure_app_running_checks_health_then_spawns(monkeypatch):
    from brain_scrap.desktop import native_host
    calls = iter([False, False, True])
    monkeypatch.setattr(native_host, "_health_ok", lambda port: next(calls))
    spawned = []
    monkeypatch.setattr(native_host.subprocess, "Popen", lambda *args, **kwargs: spawned.append((args, kwargs)))
    monkeypatch.setattr(native_host.time, "sleep", lambda _: None)
    assert native_host.ensure_app_running(timeout=1)
    assert len(spawned) == 1
    args, kwargs = spawned[0]
    assert args[0][1:] == ["-m", "brain_scrap"]
    assert kwargs["cwd"] == str(native_host._project_root())
    expected = (getattr(native_host.subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(native_host.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(native_host.subprocess, "CREATE_NO_WINDOW", 0x08000000))
    assert kwargs["creationflags"] == expected


class _Pipeline:
    def add_listener(self, listener):
        pass

    def remove_listener(self, listener):
        pass

    def test_connections(self):
        return {"message": "ok"}


def test_cors_allows_browser_extension_origin(tmp_path):
    jobs = JobStore(tmp_path)
    client = TestClient(create_app(_Pipeline(), SettingsStore(tmp_path), SecretStore(tmp_path), jobs))

    response = client.get("/api/health", headers={"Origin": "chrome-extension://abcdefghijklmnop"})

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "chrome-extension://abcdefghijklmnop"


@pytest.mark.skipif(not shutil.which('node'), reason='Node is required for the extension JavaScript smoke test')
def test_extension_captures_visible_tab_text():
    script = r'''
const fs = require('fs');
const vm = require('vm');
const elements = new Map();
const tab = {id: 7, url: 'https://example.com/page'};
let posted = null;
function element(selector) {
  if (!elements.has(selector)) {
    elements.set(selector, { textContent: '', value: '', dataset: {}, disabled: false,
      classList: {toggle() {}}, addEventListener(name, fn) { this[name] = fn; },
      querySelector() { return element('child'); }, replaceChildren() {}, append() {},
      setAttribute() {}, removeAttribute() {} });
  }
  return elements.get(selector);
}
const document = {title: 'A page', body: {innerText: 'Visible source text'},
  querySelector(selector) { return selector === 'article' ? {innerText: 'Visible source text'} : element(selector); },
  createElement() { return element('created'); }};
const chrome = {tabs: {query: async () => [tab]},
  storage: {local: {get: async defaults => defaults}},
  scripting: {executeScript: async options => [{result: options.func()}]},
  runtime: {sendNativeMessage() { throw new Error('Unexpected native launch'); }}};
const fetch = async (url, options) => {
  if (url.endsWith('/api/capture-visible-page')) { posted = JSON.parse(options.body); return {ok: true}; }
  return {ok: true, json: async () => []};
};
const ctx = {document, chrome, fetch, URL, location: {href: tab.url}, setTimeout, clearTimeout, console};
vm.runInNewContext(fs.readFileSync('extension/popup.js', 'utf8'), ctx);
setTimeout(() => {
  element('#capture-visible').click();
  setTimeout(() => {
    if (!posted || posted.url !== tab.url || posted.title !== 'A page' || posted.text !== 'Visible source text') {
      console.error('The visible tab content was not sent correctly'); process.exitCode = 1;
    }
  }, 20);
}, 20);
'''
    result = subprocess.run([shutil.which('node'), '-'], input=script, text=True, encoding='utf-8', cwd=ROOT, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not shutil.which('node'), reason='Node is required for the extension JavaScript smoke test')
def test_transcript_button_opens_local_page_without_posting_audio():
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('node:assert/strict');
const elements = new Map();
function element(selector) {
  if (!elements.has(selector)) elements.set(selector, {
    addEventListener(type, fn) { this[type] = fn; },
    querySelector: element, replaceChildren() {}, append() {}, classList: {toggle() {}}
  });
  return elements.get(selector);
}
let opened;
const posts = [];
const chrome = {
  storage: {local: {get: async defaults => defaults}},
  tabs: {
    query: async () => [{id: 1, url:'https://youtube.com/shorts/video_1?si=private'}],
    create: async ({url}) => {opened = url;}
  },
  runtime: {}
};
const document = {querySelector:element, createElement:element};
const fetch = async (url, options) => {
  if (options?.method === 'POST') posts.push(url);
  return {ok:true, json: async () => []};
};
vm.runInNewContext(fs.readFileSync('extension/popup.js','utf8'), {chrome,document,URL,fetch});
setImmediate(() => {
  const button = element('#quick-transcript');
  button.click({currentTarget:button});
  setImmediate(() => {
    assert.equal(opened, 'http://127.0.0.1:18765/transcricao#url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3Dvideo_1');
    assert.equal(posts.length,0);
  });
});
'''
    result = subprocess.run([shutil.which('node'), '-'], input=script, text=True, encoding='utf-8',
                            cwd=ROOT, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_popup_html_structure_single_primary_note_field_and_svg_icons():
    from html.parser import HTMLParser

    class _PopupParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack = []
            self.elements = []

        def handle_starttag(self, tag, attrs):
            attr_map = dict(attrs)
            classes = set(attr_map.get("class", "").split())
            node = {
                "tag": tag,
                "id": attr_map.get("id"),
                "attrs": attr_map,
                "classes": classes,
                "svgs": 0,
                "text": [],
                "ancestors": [parent["id"] for parent in self.stack if parent.get("id")],
            }
            if tag == "svg":
                for parent in self.stack:
                    parent["svgs"] += 1
            self.elements.append(node)
            self.stack.append(node)

        def handle_endtag(self, tag):
            for idx in range(len(self.stack) - 1, -1, -1):
                if self.stack[idx]["tag"] == tag:
                    del self.stack[idx:]
                    break

        def handle_data(self, data):
            for parent in self.stack:
                parent["text"].append(data)

    html = (EXTENSION / "popup.html").read_text(encoding="utf-8")
    parser = _PopupParser()
    parser.feed(html)

    by_id = {el["id"]: el for el in parser.elements if el["id"]}

    # Exactly one .primary button in the entire popup: #capture-page
    primary_elements = [el for el in parser.elements if "primary" in el["classes"]]
    assert len(primary_elements) == 1
    assert primary_elements[0]["tag"] == "button"
    assert primary_elements[0]["id"] == "capture-page"
    assert primary_elements[0]["svgs"] >= 1

    # Optional note textarea exists
    assert "capture-note" in by_id
    assert by_id["capture-note"]["tag"] == "textarea"

    # All required IDs preserved
    required_ids = {
        "capture-page", "choose-capture", "quick-transcript", "capture-visible",
        "meeting-start", "meeting-mute", "meeting-stop", "meeting-retry", "meeting-status",
        "manual-form", "manual-url", "recent-list", "refresh", "offline", "start-app",
        "active-url", "connection", "notice",
    }
    assert required_ids.issubset(by_id.keys())

    # Secondary buttons have SVG icons and accessible title/aria-label preserving full names
    expected_secondary = {
        "choose-capture": "Markdown e design · Escolher captura",
        "quick-transcript": "Transcrição rápida",
        "capture-visible": "Capture visible text",
        "meeting-start": "Gravar reunião",
        "meeting-mute": "Silenciar microfone",
        "meeting-stop": "Parar e transcrever",
        "meeting-retry": "Reenviar gravação",
    }
    for btn_id, expected_label in expected_secondary.items():
        btn = by_id[btn_id]
        assert btn["tag"] == "button"
        assert "primary" not in btn["classes"], f"{btn_id} must not be a primary button"
        assert btn["svgs"] >= 1, f"{btn_id} must contain an inline SVG icon"
        assert btn["attrs"].get("title") == expected_label
        assert btn["attrs"].get("aria-label") == expected_label

    # Manual form submit button has SVG icon and Save link attributes
    manual_buttons = [
        el for el in parser.elements
        if el["tag"] == "button" and "manual-form" in el["ancestors"]
    ]
    assert len(manual_buttons) == 1
    assert manual_buttons[0]["svgs"] >= 1
    assert manual_buttons[0]["attrs"].get("title") == "Save link"
    assert manual_buttons[0]["attrs"].get("aria-label") == "Save link"

    # Every inline SVG must declare viewBox, explicit width/height, and aria-hidden="true"
    svgs = [el for el in parser.elements if el["tag"] == "svg"]
    assert len(svgs) >= 12
    assert html.count('viewBox="') == len(svgs)
    for svg in svgs:
        assert svg["attrs"].get("viewbox"), "SVG missing viewBox"
        assert svg["attrs"].get("width"), "SVG missing explicit width"
        assert svg["attrs"].get("height"), "SVG missing explicit height"
        assert svg["attrs"].get("aria-hidden") == "true", "SVG missing aria-hidden='true'"

    # Existing labels preserved without unwanted translation
    for label in (
        "Capture This Page",
        "Save link",
        "Recent Captures",
        "Settings &amp; Keys",
        "Open Local Web App",
    ):
        assert label in html


@pytest.mark.skipif(not shutil.which('node'), reason='Node is required for the extension JavaScript smoke test')
def test_extension_sends_and_clears_note_across_all_capture_flows():
    script = r'''
const fs = require('fs');
const vm = require('vm');
const assert = require('node:assert/strict');

const elements = new Map();
const tab = { id: 9, url: 'https://example.com/article' };
const requests = [];

function makeNode(tag, key) {
  const node = {
    tagName: tag,
    key,
    textContent: '',
    value: '',
    title: '',
    hidden: false,
    disabled: false,
    attrs: {},
    children: [],
    classList: { toggle() {} },
    addEventListener(name, fn) { this[name] = fn; },
    querySelector(sel) {
      if (sel === '.btn-label') return node._label || (node._label = makeNode('span', `${key}:label`));
      return element(sel);
    },
    replaceChildren(...items) { this.children = [...items]; },
    append(...items) { this.children.push(...items); },
    setAttribute(k, v) { this.attrs[k] = v; },
    removeAttribute(k) { delete this.attrs[k]; },
  };
  return node;
}

function element(selector) {
  if (!elements.has(selector)) {
    elements.set(selector, makeNode('div', selector));
  }
  return elements.get(selector);
}

const document = {
  title: 'Test Article',
  body: { innerText: 'Extracted visible body text' },
  querySelector(selector) {
    if (selector === 'article') return { innerText: 'Extracted visible body text' };
    return element(selector);
  },
  createElement(tag) { return makeNode(tag, tag); },
};

const chrome = {
  tabs: { query: async () => [tab] },
  storage: { local: { get: async defaults => defaults } },
  scripting: { executeScript: async options => [{ result: options.func() }] },
  runtime: { sendNativeMessage() { throw new Error('Unexpected native launch'); } },
};

const fetch = async (url, options) => {
  if (options?.method === 'POST') {
    requests.push({ url, body: JSON.parse(options.body) });
    return { ok: true };
  }
  return { ok: true, json: async () => [] };
};

const ctx = { document, chrome, fetch, URL, location: { href: tab.url }, setTimeout, clearTimeout, console };
vm.runInNewContext(fs.readFileSync('extension/popup.js', 'utf8'), ctx);

const tick = () => new Promise(resolve => setTimeout(resolve, 25));

(async () => {
  await tick();

  // 1. Capture This Page WITH note -> sends trimmed note and clears #capture-note
  element('#capture-note').value = '  Ler depois com foco no capítulo 3  ';
  element('#capture-page').click();
  await tick();
  assert.equal(requests.length, 1);
  assert.ok(requests[0].url.endsWith('/api/capture'));
  assert.deepEqual(requests[0].body, {
    url: tab.url,
    trigger: 'extension',
    note: 'Ler depois com foco no capítulo 3',
    submission_id: requests[0].body.submission_id,
  });
  assert.match(requests[0].body.submission_id, /^[0-9a-f-]{36}$/);
  assert.equal(element('#capture-note').value, '');

  // 2. Capture This Page with whitespace-only note -> omits note key
  element('#capture-note').value = '   \n\t  ';
  element('#capture-page').click();
  await tick();
  assert.equal(requests.length, 2);
  assert.equal('note' in requests[1].body, false);
  assert.deepEqual(requests[1].body, { url: tab.url, trigger: 'extension' });

  // 3. Capture visible text WITH note -> sends trimmed note and clears #capture-note
  element('#capture-note').value = ' Trecho importante do relatório ';
  element('#capture-visible').click();
  await tick();
  assert.equal(requests.length, 3);
  assert.ok(requests[2].url.endsWith('/api/capture-visible-page'));
  assert.deepEqual(requests[2].body, {
    url: tab.url,
    title: 'Test Article',
    text: 'Extracted visible body text',
    note: 'Trecho importante do relatório',
    submission_id: requests[2].body.submission_id,
  });
  assert.equal(element('#capture-note').value, '');

  // 4. Capture visible text with empty note -> omits note key
  element('#capture-note').value = '';
  element('#capture-visible').click();
  await tick();
  assert.equal(requests.length, 4);
  assert.equal('note' in requests[3].body, false);

  // 5. Save link (#manual-form) WITH note -> sends trimmed note and clears both fields
  element('#manual-url').value = 'https://docs.example.org/guide';
  element('#capture-note').value = ' Referência oficial ';
  element('#manual-form').submit({ preventDefault() {} });
  await tick();
  assert.equal(requests.length, 5);
  assert.ok(requests[4].url.endsWith('/api/capture'));
  assert.deepEqual(requests[4].body, {
    url: 'https://docs.example.org/guide',
    trigger: 'extension',
    note: 'Referência oficial',
    submission_id: requests[4].body.submission_id,
  });
  assert.equal(element('#manual-url').value, '');
  assert.equal(element('#capture-note').value, '');

  // 6. Save link with whitespace-only note -> omits note key
  element('#manual-url').value = 'https://docs.example.org/other';
  element('#capture-note').value = '   ';
  element('#manual-form').submit({ preventDefault() {} });
  await tick();
  assert.equal(requests.length, 6);
  assert.equal('note' in requests[5].body, false);
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
'''
    result = subprocess.run([shutil.which('node'), '-'], input=script, text=True, encoding='utf-8',
                            cwd=ROOT, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr



@pytest.mark.skipif(not shutil.which('node'), reason='Node is required for the extension JavaScript smoke test')
def test_extension_renders_user_note_in_recent_captures():
    script = r'''
const fs = require('fs');
const vm = require('vm');
const assert = require('node:assert/strict');

const elements = new Map();

function makeNode(tag) {
  return {
    tagName: tag,
    className: '',
    textContent: '',
    value: '',
    title: '',
    hidden: false,
    disabled: false,
    children: [],
    get childElementCount() { return this.children.length; },
    classList: { toggle() {} },
    addEventListener(name, fn) { this[name] = fn; },
    querySelector(sel) { return element(sel); },
    replaceChildren(...items) { this.children = [...items]; },
    append(...items) { this.children.push(...items); },
    setAttribute() {},
    removeAttribute() {},
  };
}

function element(selector) {
  if (!elements.has(selector)) elements.set(selector, makeNode('div'));
  return elements.get(selector);
}

const jobsPayload = [
  {
    id: 'job-1',
    title: 'Design Notes',
    url: 'https://example.com/design',
    status: 'completed',
    user_note: 'Revisar <script>alert(1)</script> & aplicar "padrão" na sprint.',
  },
  {
    id: 'job-2',
    title: 'No Note Item',
    url: 'https://example.com/plain',
    status: 'completed',
    user_note: '   ',
  },
  {
    id: 'job-3',
    title: 'Appended Note Item',
    url: 'https://example.com/existing',
    status: 'completed',
    stage_message: 'note_appended',
    user_note: 'Nova observação anexada à captura existente.',
  },
];

const document = {
  querySelector: element,
  createElement: makeNode,
};

const chrome = {
  tabs: { query: async () => [{ id: 1, url: 'https://example.com' }] },
  storage: { local: { get: async defaults => defaults } },
  runtime: {},
};

const fetch = async () => ({ ok: true, json: async () => jobsPayload });

vm.runInNewContext(fs.readFileSync('extension/popup.js', 'utf8'), { chrome, document, URL, fetch, setTimeout, clearTimeout, console });

setTimeout(() => {
  try {
    const recent = element('#recent-list');
    assert.equal(recent.children.length, 3);

    const firstNotes = recent.children[0].children.filter(c => c.className === 'item-note');
    assert.equal(firstNotes.length, 1);
    assert.equal(firstNotes[0].textContent, 'Revisar <script>alert(1)</script> & aplicar "padrão" na sprint.');
    assert.equal(firstNotes[0].title, 'Revisar <script>alert(1)</script> & aplicar "padrão" na sprint.');

    const secondNotes = recent.children[1].children.filter(c => c.className === 'item-note');
    assert.equal(secondNotes.length, 0);

    const thirdItem = recent.children[2];
    const thirdBadges = thirdItem.children.find(c => c.className === 'meta-row').children;
    assert.equal(thirdBadges[0].textContent, 'Note added');
    const thirdNotes = thirdItem.children.filter(c => c.className === 'item-note');
    assert.equal(thirdNotes.length, 1);
    assert.equal(thirdNotes[0].textContent, 'Nova observação anexada à captura existente.');
    const thirdMessages = thirdItem.children.filter(c => c.className === 'item-message');
    assert.equal(thirdMessages.length, 1);
    assert.equal(thirdMessages[0].textContent, 'Note added to existing capture.');
  } catch (err) {
    console.error(err);
    process.exitCode = 1;
  }
}, 30);
'''
    result = subprocess.run([shutil.which('node'), '-'], input=script, text=True, encoding='utf-8',
                            cwd=ROOT, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr



@pytest.mark.skipif(not shutil.which('node'), reason='Node is required for the extension JavaScript smoke test')
def test_extension_persists_draft_note_across_popup_reopen():
    script = r'''
const fs = require('fs');
const vm = require('vm');
const assert = require('node:assert/strict');

const popupSource = fs.readFileSync('extension/popup.js', 'utf8');
const tab = { id: 12, url: 'https://example.com/persist' };
const tick = () => new Promise(resolve => setTimeout(resolve, 25));

function createChromeStorage(backing) {
  return {
    local: {
      async get(defaults) {
        if (typeof defaults === 'string') return { [defaults]: backing[defaults] };
        const result = { ...defaults };
        for (const key of Object.keys(result)) {
          if (Object.prototype.hasOwnProperty.call(backing, key)) result[key] = backing[key];
        }
        return result;
      },
      async set(values) {
        Object.assign(backing, values);
      },
      async remove(keys) {
        for (const key of Array.isArray(keys) ? keys : [keys]) delete backing[key];
      },
    },
  };
}

function openPopup({ storageBacking, fetchImpl, useLocalStorageFallback = false, localBacking = {} }) {
  const elements = new Map();
  function makeNode(tag, key) {
    const node = {
      tagName: tag,
      key,
      textContent: '',
      value: '',
      title: '',
      hidden: false,
      disabled: false,
      attrs: {},
      children: [],
      listeners: {},
      classList: { toggle() {} },
      addEventListener(name, fn) {
        this[name] = fn;
        (this.listeners[name] ||= []).push(fn);
      },
      dispatch(name, event = {}) {
        for (const fn of this.listeners[name] || []) fn(event);
      },
      querySelector(sel) {
        if (sel === '.btn-label') return node._label || (node._label = makeNode('span', `${key}:label`));
        return element(sel);
      },
      replaceChildren(...items) { this.children = [...items]; },
      append(...items) { this.children.push(...items); },
      setAttribute(k, v) { this.attrs[k] = v; },
      removeAttribute(k) { delete this.attrs[k]; },
    };
    return node;
  }
  function element(selector) {
    if (!elements.has(selector)) elements.set(selector, makeNode('div', selector));
    return elements.get(selector);
  }
  const document = {
    title: 'Persist Test',
    body: { innerText: 'Visible body content' },
    querySelector(selector) {
      if (selector === 'article') return { innerText: 'Visible body content' };
      return element(selector);
    },
    createElement(tag) { return makeNode(tag, tag); },
  };
  const chrome = {
    tabs: { query: async () => [tab] },
    scripting: { executeScript: async options => [{ result: options.func() }] },
    runtime: { sendNativeMessage() { throw new Error('Unexpected native launch'); } },
    ...(useLocalStorageFallback
      ? { storage: { local: { get: async defaults => defaults } } }
      : { storage: createChromeStorage(storageBacking) }),
  };
  const localStorage = {
    getItem(k) { return Object.prototype.hasOwnProperty.call(localBacking, k) ? localBacking[k] : null; },
    setItem(k, v) { localBacking[k] = String(v); },
    removeItem(k) { delete localBacking[k]; },
  };
  const ctx = {
    document,
    chrome,
    fetch: fetchImpl,
    URL,
    location: { href: tab.url },
    setTimeout,
    clearTimeout,
    console,
    ...(useLocalStorageFallback ? { localStorage } : {}),
  };
  vm.runInNewContext(popupSource, ctx);
  return { element };
}

(async () => {
  const backing = {};
  let failPost = false;
  const fetchImpl = async (url, options) => {
    if (options?.method === 'POST') {
      if (failPost) return { ok: false, status: 500 };
      return { ok: true, status: 200 };
    }
    return { ok: true, json: async () => [] };
  };

  // 1. Type a note, close popup, reopen -> restored verbatim in #capture-note
  let popup = openPopup({ storageBacking: backing, fetchImpl });
  await tick();
  const noteInput = popup.element('#capture-note');
  noteInput.value = 'Ideia para revisar depois\n- ponto 1';
  noteInput.dispatch('input');
  await tick();
  assert.equal(backing.brainScrapDraftNote, 'Ideia para revisar depois\n- ponto 1');

  popup = openPopup({ storageBacking: backing, fetchImpl });
  await tick();
  assert.equal(popup.element('#capture-note').value, 'Ideia para revisar depois\n- ponto 1');

  // 2. Submission failure preserves draft in field and storage across reopen
  failPost = true;
  popup.element('#capture-page').click();
  await tick();
  assert.equal(popup.element('#capture-note').value, 'Ideia para revisar depois\n- ponto 1');
  assert.equal(backing.brainScrapDraftNote, 'Ideia para revisar depois\n- ponto 1');

  popup = openPopup({ storageBacking: backing, fetchImpl });
  await tick();
  assert.equal(popup.element('#capture-note').value, 'Ideia para revisar depois\n- ponto 1');

  // 3. Successful capture clears field AND storage -> reopen brings empty field
  failPost = false;
  popup.element('#capture-page').click();
  await tick();
  assert.equal(popup.element('#capture-note').value, '');
  assert.equal('brainScrapDraftNote' in backing, false);

  popup = openPopup({ storageBacking: backing, fetchImpl });
  await tick();
  assert.equal(popup.element('#capture-note').value, '');

  // 4. Visible page capture error preserves draft, then success clears it
  popup.element('#capture-note').value = 'Nota de texto visível';
  popup.element('#capture-note').dispatch('input');
  await tick();
  failPost = true;
  popup.element('#capture-visible').click();
  await tick();
  assert.equal(popup.element('#capture-note').value, 'Nota de texto visível');
  assert.equal(backing.brainScrapDraftNote, 'Nota de texto visível');

  failPost = false;
  popup.element('#capture-visible').click();
  await tick();
  assert.equal(popup.element('#capture-note').value, '');
  assert.equal('brainScrapDraftNote' in backing, false);

  // 5. Manual clearing by user removes persisted draft
  popup.element('#capture-note').value = 'Rascunho temporário';
  popup.element('#capture-note').dispatch('input');
  await tick();
  assert.equal(backing.brainScrapDraftNote, 'Rascunho temporário');
  popup.element('#capture-note').value = '';
  popup.element('#capture-note').dispatch('input');
  await tick();
  assert.equal('brainScrapDraftNote' in backing, false);

  popup = openPopup({ storageBacking: backing, fetchImpl });
  await tick();
  assert.equal(popup.element('#capture-note').value, '');

  // 6. Fallback to localStorage when chrome.storage.local.set is unavailable
  const localBacking = {};
  popup = openPopup({ storageBacking: {}, fetchImpl, useLocalStorageFallback: true, localBacking });
  await tick();
  popup.element('#capture-note').value = 'Salvo via localStorage';
  popup.element('#capture-note').dispatch('input');
  await tick();
  assert.equal(localBacking.brainScrapDraftNote, 'Salvo via localStorage');

  popup = openPopup({ storageBacking: {}, fetchImpl, useLocalStorageFallback: true, localBacking });
  await tick();
  assert.equal(popup.element('#capture-note').value, 'Salvo via localStorage');
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
'''
    result = subprocess.run([shutil.which('node'), '-'], input=script, text=True, encoding='utf-8',
                            cwd=ROOT, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not shutil.which('node'), reason='Node is required for the extension JavaScript smoke test')
def test_extension_adds_note_to_existing_capture_with_draft_persistence_and_error_handling():
    script = r'''
const fs = require('fs');
const vm = require('vm');
const assert = require('node:assert/strict');

const popupSource = fs.readFileSync('extension/popup.js', 'utf8');
const tab = { id: 15, url: 'https://example.com/existing-notes' };
const tick = () => new Promise(resolve => setTimeout(resolve, 25));

function createChromeStorage(backing) {
  return {
    local: {
      async get(defaults) {
        if (typeof defaults === 'string') return { [defaults]: backing[defaults] };
        const result = { ...defaults };
        for (const key of Object.keys(result)) {
          if (Object.prototype.hasOwnProperty.call(backing, key)) result[key] = backing[key];
        }
        return result;
      },
      async set(values) {
        Object.assign(backing, values);
      },
      async remove(keys) {
        for (const key of Array.isArray(keys) ? keys : [keys]) delete backing[key];
      },
    },
  };
}

function findNode(root, predicate) {
  if (!root) return null;
  if (predicate(root)) return root;
  for (const child of root.children || []) {
    const found = findNode(child, predicate);
    if (found) return found;
  }
  return null;
}

function openPopup({ storageBacking, fetchImpl, useLocalStorageFallback = false, localBacking = {} }) {
  const elements = new Map();
  function makeNode(tag, key = tag) {
    const classes = new Set();
    const node = {
      tagName: tag,
      key,
      get className() { return [...classes].join(' '); },
      set className(val) {
        classes.clear();
        for (const token of String(val || '').split(/\s+/).filter(Boolean)) classes.add(token);
      },
      textContent: '',
      value: '',
      title: '',
      placeholder: '',
      rows: 0,
      hidden: false,
      disabled: false,
      focused: false,
      attrs: {},
      children: [],
      listeners: {},
      get childElementCount() { return this.children.length; },
      classList: {
        contains(name) { return classes.has(name); },
        toggle(name, force) {
          if (force === undefined) {
            if (classes.has(name)) { classes.delete(name); return false; }
            classes.add(name); return true;
          }
          if (force) classes.add(name); else classes.delete(name);
          return Boolean(force);
        },
      },
      focus() { this.focused = true; },
      addEventListener(name, fn) {
        this[name] = fn;
        (this.listeners[name] ||= []).push(fn);
      },
      dispatch(name, event = {}) {
        for (const fn of this.listeners[name] || []) fn(event);
      },
      querySelector(sel) {
        if (sel === '.btn-label') {
          return findNode(node, c => c !== node && c.classList?.contains('btn-label'))
            || (node._label || (node._label = makeNode('span', `${key}:label`)));
        }
        return element(sel);
      },
      replaceChildren(...items) { this.children = [...items]; },
      append(...items) { this.children.push(...items); },
      setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'class') this.className = v; },
      removeAttribute(k) { delete this.attrs[k]; },
    };
    return node;
  }
  function element(selector) {
    if (!elements.has(selector)) elements.set(selector, makeNode('div', selector));
    return elements.get(selector);
  }
  const document = {
    title: 'Existing Captures Test',
    body: { innerText: 'Body text' },
    querySelector: element,
    createElement(tag) { return makeNode(tag, tag); },
    createElementNS(ns, tag) { const n = makeNode(tag, tag); n.ns = ns; return n; },
  };
  const chrome = {
    tabs: { query: async () => [tab], create: async () => {} },
    runtime: { sendNativeMessage() { throw new Error('Unexpected native launch'); } },
    ...(useLocalStorageFallback
      ? { storage: { local: { get: async defaults => defaults } } }
      : { storage: createChromeStorage(storageBacking) }),
  };
  const localStorage = {
    getItem(k) { return Object.prototype.hasOwnProperty.call(localBacking, k) ? localBacking[k] : null; },
    setItem(k, v) { localBacking[k] = String(v); },
    removeItem(k) { delete localBacking[k]; },
  };
  const ctx = {
    document,
    chrome,
    fetch: fetchImpl,
    URL,
    location: { href: tab.url },
    setTimeout,
    clearTimeout,
    console,
    ...(useLocalStorageFallback ? { localStorage } : {}),
  };
  vm.runInNewContext(popupSource, ctx);
  return { element };
}

(async () => {
  let jobs = [
    {
      id: 'job-done-1',
      title: 'Saved Article',
      url: 'https://example.com/saved',
      status: 'completed',
      saved_path: 'Vault/Saved Article.md',
      deep_link: 'obsidian://open?vault=Vault&file=Saved%20Article',
      user_note: '',
    },
    {
      id: 'job-pending-2',
      title: 'Queued Link',
      url: 'https://example.com/queued',
      status: 'queued',
    },
    {
      id: 'job-failed-3',
      title: 'Failed Link',
      url: 'https://example.com/failed',
      status: 'failed',
      error: 'Timeout',
    },
    {
      id: 'job-nofile-4',
      title: 'Completed Without Path',
      url: 'https://example.com/nofile',
      status: 'completed',
    },
  ];
  const notePosts = [];
  let postError = null;

  const fetchImpl = async (url, options) => {
    if (options?.method === 'POST' && url.includes('/api/jobs/') && url.endsWith('/note')) {
      const body = JSON.parse(options.body);
      notePosts.push({ url, body });
      if (postError) {
        return { ok: false, status: postError.status, json: async () => ({ detail: postError.detail }) };
      }
      jobs = jobs.map(j => (j.id === 'job-done-1'
        ? { ...j, user_note: `Formatada: ${body.note}`, stage_message: 'note_appended' }
        : j));
      return { ok: true, status: 200, json: async () => jobs[0] };
    }
    return { ok: true, status: 200, json: async () => jobs };
  };

  const backing = {};
  let popup = openPopup({ storageBacking: backing, fetchImpl });
  await tick();

  // 1. Add note button rendered ONLY on completed capture with saved file/deep_link, with SVG icon and accessible attrs
  const recent = popup.element('#recent-list');
  assert.equal(recent.children.length, 4);

  const doneCard = recent.children[0];
  const addBtn = findNode(doneCard, n => n.classList?.contains('add-note-btn'));
  assert.ok(addBtn, 'Completed job with saved_path must render .add-note-btn');
  assert.equal(addBtn.attrs.title, 'Add note to this capture');
  assert.equal(addBtn.attrs['aria-label'], 'Add note to this capture');
  const addBtnSvg = findNode(addBtn, n => n.tagName === 'svg');
  assert.ok(addBtnSvg, '.add-note-btn must contain an inline SVG icon');
  assert.equal(addBtnSvg.attrs.viewBox, '0 0 24 24');
  assert.equal(addBtnSvg.attrs['aria-hidden'], 'true');
  assert.equal(findNode(addBtn, n => n.classList?.contains('btn-label')).textContent, 'Add note');

  for (const idx of [1, 2, 3]) {
    assert.equal(
      findNode(recent.children[idx], n => n.classList?.contains('add-note-btn')),
      null,
      `Job index ${idx} should not render .add-note-btn`
    );
  }

  // 2. Open inline form, type draft, close & reopen popup -> draft restored when clicking Add note again
  const inlineForm = findNode(doneCard, n => n.classList?.contains('inline-note-form'));
  const inlineInput = findNode(doneCard, n => n.classList?.contains('inline-note-input'));
  assert.equal(inlineForm.hidden, true);

  addBtn.dispatch('click');
  assert.equal(inlineForm.hidden, false);
  assert.equal(inlineInput.focused, true);

  inlineInput.value = '  Conectar com projeto Alfa  ';
  inlineInput.dispatch('input');
  await tick();
  assert.deepEqual({ ...backing.brainScrapJobDraftNotes }, { 'job-done-1': '  Conectar com projeto Alfa  ' });

  // Escape closes inline form cleanly
  inlineInput.dispatch('keydown', { key: 'Escape', preventDefault() {} });
  assert.equal(inlineForm.hidden, true);

  // Reopen popup fresh -> draft persisted per job.id is restored when opening Add note
  popup = openPopup({ storageBacking: backing, fetchImpl });
  await tick();
  const reopenedCard = popup.element('#recent-list').children[0];
  const reopenedAddBtn = findNode(reopenedCard, n => n.classList?.contains('add-note-btn'));
  const reopenedForm = findNode(reopenedCard, n => n.classList?.contains('inline-note-form'));
  const reopenedInput = findNode(reopenedCard, n => n.classList?.contains('inline-note-input'));
  assert.equal(reopenedAddBtn.classList.contains('has-draft'), true);

  reopenedAddBtn.dispatch('click');
  assert.equal(reopenedForm.hidden, false);
  assert.equal(reopenedInput.value, '  Conectar com projeto Alfa  ');

  // 3. HTTP error preserves typed draft in textarea and storage and displays error detail
  postError = { status: 409, detail: 'Nota original não encontrada no vault.' };
  reopenedForm.dispatch('submit', { preventDefault() {} });
  await tick();
  assert.equal(notePosts.length, 1);
  assert.equal(notePosts[0].url, 'http://127.0.0.1:18765/api/jobs/job-done-1/note');
  assert.equal(notePosts[0].body.note, 'Conectar com projeto Alfa');
  assert.match(notePosts[0].body.submission_id, /^[0-9a-f-]{36}$/);
  assert.equal(reopenedInput.value, '  Conectar com projeto Alfa  ');
  assert.deepEqual({ ...backing.brainScrapJobDraftNotes }, { 'job-done-1': '  Conectar com projeto Alfa  ' });
  assert.equal(popup.element('#notice').textContent, 'Nota original não encontrada no vault.');
  assert.equal(popup.element('#notice').classList.contains('error'), true);

  // 4. Successful submission via Ctrl+Enter clears draft, reloads jobs, displays user_note
  postError = null;
  reopenedInput.dispatch('keydown', { key: 'Enter', ctrlKey: true, preventDefault() {} });
  await tick();
  assert.equal(notePosts.length, 2);
  assert.deepEqual(notePosts[1].body, notePosts[0].body);
  assert.equal('brainScrapJobDraftNotes' in backing, false);
  assert.equal(popup.element('#notice').textContent, 'Note added!');

  const reloadedCard = popup.element('#recent-list').children[0];
  const noteEl = findNode(reloadedCard, n => n.classList?.contains('item-note'));
  assert.ok(noteEl, 'Reloaded capture card must display updated user_note');
  assert.equal(noteEl.textContent, 'Formatada: Conectar com projeto Alfa');
  assert.equal(noteEl.title, 'Formatada: Conectar com projeto Alfa');

  // 5. localStorage fallback persists per-job draft when chrome.storage.local.set is unavailable
  const localBacking = {};
  let fallbackPopup = openPopup({ storageBacking: {}, fetchImpl, useLocalStorageFallback: true, localBacking });
  await tick();
  const fbCard = fallbackPopup.element('#recent-list').children[0];
  findNode(fbCard, n => n.classList?.contains('add-note-btn')).dispatch('click');
  const fbInput = findNode(fbCard, n => n.classList?.contains('inline-note-input'));
  fbInput.value = 'Rascunho localStorage';
  fbInput.dispatch('input');
  await tick();
  assert.deepEqual(JSON.parse(localBacking.brainScrapJobDraftNotes), { 'job-done-1': 'Rascunho localStorage' });

  fallbackPopup = openPopup({ storageBacking: {}, fetchImpl, useLocalStorageFallback: true, localBacking });
  await tick();
  const fbCard2 = fallbackPopup.element('#recent-list').children[0];
  findNode(fbCard2, n => n.classList?.contains('add-note-btn')).dispatch('click');
  assert.equal(findNode(fbCard2, n => n.classList?.contains('inline-note-input')).value, 'Rascunho localStorage');
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
'''
    result = subprocess.run([shutil.which('node'), '-'], input=script, text=True, encoding='utf-8',
                            cwd=ROOT, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr





@pytest.mark.skipif(not shutil.which('node'), reason='Node required')
def test_capture_identity_survives_lost_response_and_popup_reopen():
    script = r'''
const fs=require('fs'), vm=require('vm'), assert=require('node:assert/strict');
const source=fs.readFileSync('extension/popup.js','utf8').replace('void initialize();','');
const storage={}, sent=[];
let fail=true, storageFails=false;
function popup() {
  const nodes={};
  function el(sel) { return nodes[sel] ||= {value:'', disabled:false, textContent:'', classList:{toggle(){}}, setAttribute(){}, removeAttribute(){}, querySelector(){return {textContent:''}}}; }
  const chrome={storage:{local:{get:async d=>Object.fromEntries(Object.entries(d).map(([k,v])=>[k,storage[k]??v])), set:async obj=>{if(storageFails) throw new Error('storage failed'); Object.assign(storage,obj)}, remove:async k=>delete storage[k]}}, runtime:{}, scripting:{executeScript:async()=>[{result:{url:'https://example.org/a',title:'Fonte',text:'Texto visível'}}]}};
  const fetch=async (url,opt)=>{ if(opt?.method==='POST'){sent.push(JSON.parse(opt.body)); if(fail) throw new TypeError('response lost'); return {ok:true};} return {ok:true,json:async()=>[]}; };
  const ctx={chrome,fetch,URL,document:{querySelector:el},console};
  vm.createContext(ctx); vm.runInContext(source,ctx);
  vm.runInContext('ensureBackendRunning = async () => { throw new Error("offline") }; loadJobs = async () => {}',ctx);
  return {ctx,el};
}
(async()=>{
  let p=popup(); await p.ctx.loadOperations(); p.el('#capture-note').value='Ideia preservada';
  await p.ctx.saveDraftNote('Ideia preservada');
  await p.ctx.submitCapture('https://example.org/a', p.el('#capture-page'));
  assert.equal(sent.length,1); assert.equal(p.el('#capture-note').value,'Ideia preservada');
  const first=sent[0].submission_id;
  p=popup(); await p.ctx.loadOperations(); await p.ctx.restoreCaptureNote();
  assert.equal(p.el('#capture-note').value,'Ideia preservada'); fail=false;
  await p.ctx.submitCapture('https://example.org/a', p.el('#capture-page'));
  assert.equal(sent[1].submission_id,first); assert.equal(p.el('#capture-note').value,'');
  p.el('#capture-note').value='Ideia preservada';
  await p.ctx.submitCapture('https://example.org/a', p.el('#capture-page'));
  assert.notEqual(sent[2].submission_id,first);
  fail=true; p=popup(); await p.ctx.loadOperations();
  let input={value:'Nota no histórico', disabled:false, focus(){}};
  await p.ctx.saveJobDraftNote('job-1', input.value);
  await p.ctx.submitJobNote('job-1',input,p.el('#send'),{},null);
  const historyId=sent[3].submission_id;
  p=popup(); await p.ctx.loadOperations(); await p.ctx.loadJobDraftNotes(); fail=false;
  input={value:storage.brainScrapJobDraftNotes['job-1'], disabled:false, focus(){}};
  await p.ctx.submitJobNote('job-1',input,p.el('#send'),{},null);
  assert.equal(sent[4].submission_id,historyId);
  fail=true; p=popup(); await p.ctx.loadOperations();
  p.el('#capture-note').value='Nota visível'; await p.ctx.saveDraftNote('Nota visível');
  await p.ctx.submitVisiblePage({id:1,url:'https://example.org/a'},p.el('#visible'));
  const visibleId=sent[5].submission_id;
  p=popup(); await p.ctx.loadOperations(); await p.ctx.restoreCaptureNote(); fail=false;
  await p.ctx.submitVisiblePage({id:1,url:'https://example.org/a'},p.el('#visible'));
  assert.equal(sent[6].submission_id,visibleId);
  p=popup(); await p.ctx.loadOperations(); p.el('#capture-note').value='Não perder'; storageFails=true;
  await p.ctx.submitCapture('https://example.org/a',p.el('#capture-page'));
  assert.equal(sent.length,7); assert.equal(p.el('#capture-note').value,'Não perder');
})().catch(e=>{console.error(e);process.exitCode=1});
'''
    result = subprocess.run([shutil.which('node'), '-'], input=script, text=True, encoding='utf-8', cwd=ROOT, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(__import__('sys').platform != 'win32', reason='Requires installed Edge on Windows')
def test_unpacked_extension_reopens_draft_in_isolated_chromium_profile(tmp_path):
    from playwright.sync_api import sync_playwright, Error, expect
    extension = str(EXTENSION.resolve())
    requests = []
    failing = [True]
    recovery = [False]
    with sync_playwright() as p:
        try:
            context = p.chromium.launch_persistent_context(str(tmp_path / 'profile'), channel='msedge', headless=True,
                args=['--disable-extensions-except=' + extension, '--load-extension=' + extension])
        except Error as exc:
            pytest.skip(f'Edge indisponível: {exc}')
        try:
            worker = context.service_workers[0] if context.service_workers else context.wait_for_event('serviceworker', timeout=12000)
            extension_base = worker.url.rsplit('/', 1)[0]
            context.pages[0].goto('about:blank')
            def respond(route):
                request = route.request
                if request.url.endswith('/api/jobs') and recovery[0]:
                    route.fulfill(status=200, json=[{'id':'job-failed', 'url':'https://example.org/fonte', 'status':'failed', 'trigger':'extension-page'}], headers={'Access-Control-Allow-Origin':'*'}); return
                if request.url.endswith('/pending-notes'):
                    route.fulfill(status=200, json=[{'submission_id':'11111111-1111-4111-8111-111111111111', 'body':'Texto recuperado'}], headers={'Access-Control-Allow-Origin':'*'}); return
                if request.method == 'POST' and request.url.endswith('/api/capture'):
                    requests.append(request.post_data_json)
                    if failing[0]:
                        route.fulfill(status=503, json={'detail':'falha simulada'}, headers={'Access-Control-Allow-Origin':'*'}); return
                    route.fulfill(status=200, json={'id':'synthetic'}, headers={'Access-Control-Allow-Origin':'*'}); return
                route.fulfill(status=200, json=[], headers={'Access-Control-Allow-Origin':'*'})
            context.route('http://127.0.0.1:18765/**', respond)
            page = context.new_page(); page.goto(extension_base + '/popup.html')
            expect(page.locator('#active-url')).to_contain_text('cannot be captured')
            expect(page.locator('#capture-page')).to_be_disabled()
            page.locator('#capture-note').fill('Rascunho preservado')
            page.locator('#manual-url').fill('https://example.org/fonte')
            page.locator('#manual-form button').click()
            page.locator('#notice').get_by_text('could not start', exact=False).wait_for()
            assert page.locator('#capture-note').input_value() == 'Rascunho preservado'
            first = requests[0]['submission_id']; page.close()
            failing[0] = False
            page = context.new_page(); page.goto(extension_base + '/popup.html')
            expect(page.locator('#capture-note')).to_have_value('Rascunho preservado')
            page.locator('#manual-url').fill('https://example.org/fonte')
            page.locator('#manual-form button').click()
            expect(page.locator('#capture-note')).to_have_value('')
            assert requests[1]['submission_id'] == first
            recovery[0] = True
            page.reload()
            page.get_by_role('button', name='Recuperar anotação').click()
            expect(page.get_by_text('Texto recuperado')).to_be_visible()
            page.get_by_role('button', name='Reenviar captura').click()
            expect(page.locator('#notice')).to_contain_text('Source added')
            assert requests[2]['submission_id'] == '11111111-1111-4111-8111-111111111111'
            assert requests[2]['note'] == 'Texto recuperado'
        finally:
            context.close()

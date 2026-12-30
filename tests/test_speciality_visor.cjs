const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const Module = require('node:module');
const { test } = require('node:test');

const path = 'Speciality Audition/Política de escopo.md';

class Element {
  constructor(text = '') { this.text = text; this.children = []; this.dataset = {}; this.href = ''; }
  empty() { this.children = []; }
  createEl(_, options) {
    const child = new Element(options?.text);
    this.children.push(child);
    return child;
  }
  createSpan(options) { return this.createEl('span', options); }
  addEventListener(name, callback) { this[name] = callback; }
  get textContent() { return [this.text, ...this.children.map(item => item.textContent)].join(' '); }
}

test('open Obsidian view hides an old excerpt when a new scope policy arrives', async () => {
  const marker = '---\nbrain_scrap: speciality-audition\n---\n\n';
  const original = Buffer.from('Conteúdo fictício autorizado antes da revogação.');
  const revision = createHash('sha256').update(original).digest('hex');
  const item = { path: 'Estudos/Exemplo.md', quote: 'Trecho fictício', text: 'Trecho fictício', revision, line: 1 };
  const body = marker + 'Revisão\n```speciality-data\n' +
    JSON.stringify({ items: [item], date: '2026-12-21', scope_version: 1 }) + '\n```';
  const dataPath = 'Speciality Audition/Revisões/tema/one.md';
  const receiptPath = dataPath.replace('.md', '.commit.md');
  const policy = (version, includes) => marker + JSON.stringify({ cofre: 'fake', version, includes, excludes: [] });
  const files = new Map([[path, policy(1, ['Estudos'])], [dataPath, body], [item.path, original],
    [receiptPath, marker + JSON.stringify({ id: 'one', speciality: 'tema', path: dataPath, previous: null,
      schema: 1, digest: createHash('sha256').update(body).digest('hex') })]]);
  const changes = {};
  const app = {
    vault: {
      getMarkdownFiles: () => [...files.keys()].map(path => ({ path })),
      getAbstractFileByPath: path => files.has(path) ? { path } : null,
      read: async file => files.get(file.path),
      readBinary: async file => files.get(file.path),
      on: (event, cb) => { changes[event] = cb; }
    },
    workspace: { openLinkText: async () => { throw Error('O link já foi revogado.'); } }
  };
  class Plugin {
    constructor() { this.app = app; }
    async saveData(data) { this.saved = data; }
    async loadData() { return this.saved; }
    registerMarkdownCodeBlockProcessor(_, callback) { this.processor = callback; }
  }
  class MarkdownRenderChild {
    constructor(el) { this.containerEl = el; }
    registerEvent() {}
  }
  const load = Module._load;
  let Visor;
  try {
    Module._load = function (name, ...args) {
      return name === 'obsidian' ? { Plugin, MarkdownRenderChild } : load.call(this, name, ...args);
    };
    Visor = require('../integrations/obsidian/speciality-audition/main.js');
  } finally {
    Module._load = load;
  }
  const plugin = new Visor();
  await plugin.onload();
  const root = new Element();
  let child;
  plugin.processor('tema', root, { addChild: view => { child = view; view.onload(); } });
  await child.render();
  assert.match(root.textContent, /Trecho fictício/);
  const link = root.children.find(el => el.children.some(row => row.children.some(leaf => leaf.click)))
    .children[0].children.find(leaf => leaf.click);
  files.set(path, policy(2, []));
  changes.modify({ path });
  assert.doesNotMatch(root.textContent, /Trecho fictício/);
  await child.render();
  assert.doesNotMatch(root.textContent, /Trecho fictício|Fonte · linha 1/);
  await link.click({ preventDefault() {} });
  files.set(path, policy(1, ['Estudos']));
  await child.render();
  assert.match(root.textContent, /Política de escopo indisponível/);
  assert.doesNotMatch(root.textContent, /Trecho fictício/);
});

const { Plugin, MarkdownRenderChild } = require('obsidian');
const { createHash } = require('node:crypto');

const root = 'Speciality Audition';
const idPattern = /^[a-z0-9-]{1,64}$/;
const policyPath = root + '/Política de escopo.md';

function inPolicy(policy, path) {
  if (!policy || typeof path !== 'string' || path.includes('\\')) return false;
  const value = path.toLowerCase();
  if (value.split('/').some(part => !part || part.startsWith('.')) ||
      value.startsWith(root.toLowerCase() + '/') || value.startsWith('arquivo da curadoria/')) return false;
  const matches = folder => folder === '.' || value === folder.toLowerCase() ||
    value.startsWith(folder.toLowerCase() + '/');
  return policy.includes.some(matches) && !policy.excludes.some(matches);
}

async function readPolicy(vault, floor) {
  try {
    const file = vault.getAbstractFileByPath(policyPath);
    if (!file) return null;
    const policy = JSON.parse((await vault.read(file)).split('\n\n')[1]);
    if (typeof policy.cofre !== 'string' || !Number.isSafeInteger(policy.version) || policy.version < 0 ||
        ![policy.includes, policy.excludes].every(list => Array.isArray(list) &&
          list.every(item => typeof item === 'string')) ||
        (floor && (floor.cofre !== policy.cofre || policy.version < floor.version ||
          policy.version === floor.version && floor.fingerprint && policyFingerprint(policy) !== floor.fingerprint))) return null;
    return policy;
  } catch {
    return null;
  }
}

function policyFingerprint(policy) {
  return createHash('sha256').update(JSON.stringify([
    policy.cofre, policy.version, policy.includes, policy.excludes
  ]), 'utf8').digest('hex');
}

async function currentRevision(vault, id) {
  const base = root + '/Revisões/' + id + '/';
  const files = vault.getMarkdownFiles().filter(file => file.path.startsWith(base));
  const byPath = new Map(files.map(file => [file.path, file]));
  const children = new Map();
  const payloads = new Set();
  let pending = false;
  for (const file of files) {
    if (!file.path.endsWith('.commit.md')) {
      payloads.add(file.path);
      continue;
    }
    try {
      const receipt = JSON.parse((await vault.read(file)).split('\n\n')[1]);
      if (!idPattern.test(receipt.id) || receipt.speciality !== id || receipt.schema !== 1 ||
          receipt.path !== base + receipt.id + '.md') throw Error('Revisão inválida');
      const body = await vault.read(byPath.get(receipt.path));
      if (createHash('sha256').update(body, 'utf8').digest('hex') !== receipt.digest) throw Error('Arquivo incompleto');
      const payload = JSON.parse(body.split('\n```speciality-data\n').at(-1).split('\n```')[0]);
      if (!Array.isArray(payload.items) || typeof payload.date !== 'string') throw Error('Formato inválido');
      const options = children.get(receipt.previous) || new Map();
      options.set(receipt.id, { id: receipt.id, payload });
      children.set(receipt.previous, options);
    } catch {
      pending = true;
    }
  }
  let current = null;
  const observed = new Set();
  while (children.has(current?.id || null)) {
    const key = current?.id || null;
    const options = children.get(key);
    children.delete(key);
    if (options.size !== 1) return { current, state: 'Conflito' };
    current = options.values().next().value;
    if (observed.has(current.id)) return { current: null, state: 'Conflito' };
    observed.add(current.id);
    payloads.delete(base + current.id + '.md');
  }
  const state = pending || children.size || payloads.size ? 'Atualização pendente' :
    current ? 'Atualizado neste dispositivo' : 'Sem fontes suficientes';
  return { current, state };
}

function addLink(container, app, target, label, allowed = async () => true) {
  if (typeof target !== 'string' || target.includes('\\') ||
      target.split('/').some(part => part === '..' || part === '.') ||
      !target.endsWith('.md') || !app.vault.getAbstractFileByPath(target)) return;
  const link = container.createEl('a', { text: label, href: '#' });
  link.addEventListener('click', async event => {
    event.preventDefault();
    if (!await allowed()) return;
    const heading = typeof link.dataset.anchor === 'string' ? '#' + link.dataset.anchor : '';
    void app.workspace.openLinkText(target + heading, '', event.ctrlKey);
  });
  return link;
}

class RevisionView extends MarkdownRenderChild {
  constructor(el, plugin, id) {
    super(el);
    this.app = plugin.app;
    this.plugin = plugin;
    this.id = id;
    this.sequence = 0;
    this.sourcePaths = new Set();
  }

  onload() {
    const refresh = (file, oldPath) => {
      if (file.path === policyPath || oldPath === policyPath) this.containerEl.empty();
      if (file.path.startsWith(root + '/') || this.sourcePaths.has(file.path) ||
          (typeof oldPath === 'string' && this.sourcePaths.has(oldPath))) void this.render();
    };
    for (const event of ['create', 'modify', 'delete', 'rename']) {
      this.registerEvent(this.app.vault.on(event, refresh));
    }
    void this.render();
  }

  async render() {
    const requested = ++this.sequence;
    const { current, state } = await currentRevision(this.app.vault, this.id);
    if (requested !== this.sequence) return;
    const policy = await this.plugin.policy();
    if (requested !== this.sequence) return;
    if (!policy || policy.version < (current?.payload.scope_version || 0)) {
      this.containerEl.empty();
      this.containerEl.createEl('p', { text: 'Política de escopo indisponível neste dispositivo.' });
      return;
    }
    const visible = (current?.payload.items || []).filter(item => inPolicy(policy, item.path));
    const expected = new Map(visible
      .filter(item => typeof item.path === 'string' && typeof item.revision === 'string')
      .map(item => [item.path, item.revision]));
    this.sourcePaths = new Set(expected.keys());
    const unavailable = new Set();
    for (const [path, revision] of expected) {
      try {
        const file = this.app.vault.getAbstractFileByPath(path);
        if (!file || createHash('sha256').update(Buffer.from(await this.app.vault.readBinary(file))).digest('hex') !== revision) {
          unavailable.add(path);
        }
      } catch {
        unavailable.add(path);
      }
    }
    if (requested !== this.sequence) return;
    const el = this.containerEl;
    el.empty();
    el.createEl('p', { text: unavailable.size && state === 'Atualizado neste dispositivo' ?
      'Atualização pendente. A última revisão foi preservada.' : state });
    if (!current) return;
    const { date, report, children, scope_version: scopeVersion } = current.payload;
    const items = visible;
    el.createEl('p', { text: 'Revisão ' + date + ' · ' + items.length + ' itens' });
    if (scopeVersion === policy.version) {
      const stillCurrent = async () => (await this.plugin.policy())?.version === scopeVersion;
      addLink(el, this.app, report, 'Revisão semanal', stillCurrent);
      for (const child of children || []) addLink(el.createEl('p'), this.app, child.path, child.name, stillCurrent);
    }
    const renderItems = (container, entries) => {
      const list = container.createEl('ul');
      for (const item of entries) {
        if (typeof item.text !== 'string') continue;
        const entry = list.createEl('li', { text: (item.kind || 'Técnica') + ' · ' + item.text + ' ' });
        if (unavailable.has(item.path)) {
          entry.createSpan({ text: 'Fonte mudou ou está indisponível para esta revisão' });
          continue;
        }
        const link = addLink(entry, this.app, item.path, 'Fonte · linha ' + item.line,
          async () => inPolicy(await this.plugin.policy(), item.path));
        if (link && item.anchor && /^[^#[\]\r\n]+$/.test(item.anchor)) link.dataset.anchor = item.anchor;
        if (!link && item.path) entry.createSpan({ text: 'Fonte indisponível neste dispositivo' });
      }
    };
    if (!items.length) el.createEl('p', { text: 'Sem fontes suficientes' });
    renderItems(el, items.slice(0, 12));
    const groups = new Map();
    for (const item of items.slice(12)) {
      const topic = typeof item.heading === 'string' ? item.heading : 'Geral';
      if (!groups.has(topic)) groups.set(topic, []);
      groups.get(topic).push(item);
    }
    for (const [topic, entries] of groups) {
      const details = el.createEl('details');
      details.createEl('summary', { text: topic + ' · ' + entries.length });
      renderItems(details, entries);
    }
  }
}

module.exports = class SpecialityAudition extends Plugin {
  async policy() {
    const policy = await readPolicy(this.app.vault, this.policyFloor);
    if (!policy || this.policyFloor && policy.version < this.policyFloor.version) return null;
    if (this.policyFloor?.version !== policy.version) {
      this.policyFloor = { cofre: policy.cofre, version: policy.version, fingerprint: policyFingerprint(policy) };
      const floor = this.policyFloor;
      this.policyWrite = this.policyWrite.catch(() => {}).then(() => this.saveData(floor));
    }
    await this.policyWrite;
    return policy.version === this.policyFloor.version ? policy : null;
  }

  async onload() {
    this.policyFloor = await this.loadData().catch(() => null);
    this.policyWrite = Promise.resolve();
    this.registerMarkdownCodeBlockProcessor('speciality-audition', (source, el, context) => {
      const id = source.trim();
      if (!idPattern.test(id)) return el.createEl('p', { text: 'Referência inválida' });
      context.addChild(new RevisionView(el, this, id));
    });
  }
};
module.exports.currentRevision = currentRevision;
module.exports.readPolicy = readPolicy;
module.exports.inPolicy = inPolicy;

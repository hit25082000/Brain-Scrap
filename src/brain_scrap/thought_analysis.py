"""Resumable thought analysis with local retrieval and Codex classification."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import threading
import unicodedata
from urllib.parse import quote, unquote

import yaml

from .obsidian_rag import extract_note_links, parse_markdown_note
from .codex_analysis import CodexAnalysis
from .storage.obsidian import _atomic_write, _vault_lock, sanitize_title, is_thought
from .storage.personal_notes import is_project_or_topic, resolve_links

START = '<!-- brain-scrap:links:start -->'
END = '<!-- brain-scrap:links:end -->'
ROLES = {'ideia', 'decisão', 'tarefa'}


def _body(text, sid):
    normalized = text.replace('\r\n', '\n')
    if not normalized.startswith('---\n'):
        raise ValueError('Pensamento sem metadados.')
    front, sep, body = normalized[4:].partition('\n---\n')
    meta = yaml.safe_load(front)
    if not sep or not isinstance(meta, dict) or meta.get('brain_scrap') != 'thought' or str(meta.get('submission_id')) != sid:
        raise ValueError('Identidade do pensamento inválida.')
    if body.count(START) != body.count(END) or body.count(START) > 1:
        raise ValueError('Bloco gerenciado inválido.')
    if START in body:
        body = re.sub(re.escape(START) + r'.*?' + re.escape(END), '', body, flags=re.S, count=1)
    marker = '<!-- brain-scrap:source ' + sid + ' -->'
    if body.count(marker) > 1:
        raise ValueError('Marcador de origem duplicado.')
    if marker in body:
        body = re.sub(re.escape(marker) + r'\s*\n[^\n]+', '', body, count=1)
    return body.strip()


def _normalize_name(value):
    folded = unicodedata.normalize('NFKD', value.casefold())
    return ' '.join(re.findall(r'[^\W_]+', ''.join(c for c in folded if not unicodedata.combining(c))))


def _inventory(vault):
    from .speciality_privacy import allowed_source

    targets, names, all_names = {}, {}, {}
    for path in vault.rglob('*.md'):
        if path.is_symlink() or not path.resolve().is_relative_to(vault) or any(part.startswith('.') for part in path.relative_to(vault).parts):
            continue
        if path.is_relative_to(vault / 'thoughts') or is_thought(path):
            continue
        if not allowed_source(vault, path.relative_to(vault)):
            continue
        try:
            parsed = parse_markdown_note(path.read_text(encoding='utf-8-sig'), path.stem)
        except (OSError, UnicodeError):
            continue
        rel = path.relative_to(vault).as_posix()
        words = {path.stem, parsed.title, *parsed.aliases}
        for name in words:
            normalized = _normalize_name(name) if name else ''
            if normalized: all_names.setdefault(normalized, set()).add(rel)
        if is_project_or_topic(path.relative_to(vault), parsed):
            targets[rel] = {'path': rel, 'title': parsed.title, 'excerpt': parsed.body[:1200], 'aliases': list(parsed.aliases)}
            for name in words:
                normalized = _normalize_name(name) if name else ''
                if normalized: names.setdefault(normalized, set()).add(rel)
    return targets, names, all_names


def _local_candidates(vault, body, targets, names):
    """Bounded lexical retrieval and direct links; never transmit vault contents here."""
    stop = {'para','uma','umas','como','mais','pelo','pela','pessoas','este','essa','isso','esse','pode','com','sem','que','por','dos','das','uma','uns','nos','nas'}
    def words(value):
        return {word for word in _normalize_name(value).split() if len(word) >= 3 and word not in stop}
    query = words(body)
    ranked = []
    for path in vault.rglob('*.md'):
        if path.is_symlink() or not path.resolve().is_relative_to(vault) or path.is_relative_to(vault / 'thoughts') or is_thought(path): continue
        if any(part.startswith('.') for part in path.relative_to(vault).parts): continue
        try: content = path.read_text(encoding='utf-8-sig')[:5000]
        except (OSError, UnicodeError): continue
        score = len(query & words(path.stem + ' ' + content))
        if score: ranked.append((score, path.relative_to(vault).as_posix(), content))
    selected = {}
    for _, rel, content in sorted(ranked, key=lambda v: (-v[0], v[1]))[:8]:
        if rel in targets:
            selected[rel] = None
        for link in extract_note_links(content):
            raw = link.target_raw.replace('\\', '/')
            path = raw if raw.casefold().endswith('.md') else raw + '.md'
            is_relative = path.startswith(('./', '../')) or path not in targets
            if is_relative:
                absolute = (vault / rel).parent.joinpath(path).resolve()
                if absolute.is_relative_to(vault):
                    candidate = absolute.relative_to(vault).as_posix()
                    if candidate in targets:
                        path = candidate
            if path in targets:
                selected[path] = None
            elif '/' not in raw:
                possible = names.get(_normalize_name(raw.removesuffix('.md')), set())
                if len(possible) == 1:
                    selected[next(iter(possible))] = None
    return set(list(selected)[:8])


def _target_of(link, parent, vault):
    if link.startswith('[[') and link.endswith(']]'):
        value = link[2:-2].split('|', 1)[0]
        return (vault / (value + ('' if value.lower().endswith('.md') else '.md'))).resolve()
    match = re.fullmatch(r'\[(?:\\.|[^\]\\])*\]\(([^)]+)\)', link)
    return (parent / unquote(match.group(1))).resolve() if match else None


def _link(path, parent, vault, future=False):
    relative = path.relative_to(vault).as_posix()
    if not re.search(r'[\[\]#|^]', relative):
        return '[[' + relative.removesuffix('.md') + ']]'
    label = path.stem.replace('[', r'\[').replace(']', r'\]')
    return '[' + label + '](' + quote(os.path.relpath(path, parent).replace('\\', '/'), safe='/') + ')'


def _has_evidence(body, evidence, minimum=4):
    return isinstance(evidence, str) and len(evidence.strip()) >= minimum and ' '.join(evidence.casefold().split()) in ' '.join(body.casefold().split())


def _update_frontmatter(text, roles):
    match = re.match(r'\A---(\r?\n)(.*?)(\r?\n---(?:\r?\n|$))', text, flags=re.S)
    if not match:
        raise ValueError('Frontmatter inválido.')
    newline, front, delimiter = match.group(1), match.group(2), match.group(3)
    front = re.sub(r'(?m)^papeis:[^\r\n]*(?:\r?\n(?:[ \t]+[^\r\n]*|[ \t]*-[^\r\n]*))*', '', front).strip('\r\n')
    field = 'papeis: []' if not roles else 'papeis:' + newline + newline.join('- ' + role for role in roles)
    return '---' + newline + front + newline + field + delimiter + text[match.end():]


def _replace_thought_links(text, links, sid):
    newline = '\r\n' if '\r\n' in text else '\n'
    block = (START + '\n<!-- brain-scrap:analysis ' + sid + ' -->\n' + '\n'.join(links) + '\n' + END).replace('\n', newline)
    if text.count(START) != text.count(END) or text.count(START) > 1:
        raise ValueError('Bloco gerenciado inválido.')
    if START in text:
        return re.sub(re.escape(START) + r'.*?' + re.escape(END), lambda _: block, text, count=1, flags=re.S)
    # Append after user content; source link remains separately managed.
    separator = '' if text.endswith(newline + newline) else (newline if text.endswith(newline) else newline + newline)
    return text + separator + block + newline


def _replace_scrap_links(text, sid, links, scrap, thought, vault, previous_targets):
    marker = '<!-- brain-scrap:note ' + sid + ' -->'
    if text.count(marker) != 1:
        raise ValueError('Anotação gerenciada indisponível.')
    start = text.index(marker) + len(marker)
    stop = len(text)
    following = re.search(r'(?m)^(?:<!-- brain-scrap:note [0-9a-f-]+ -->|## |<details>)', text[start:])
    if following: stop = start + following.start()
    region = text[start:stop]
    newline = '\r\n' if '\r\n' in text else '\n'
    block = (START + '\n' + '\n'.join(links) + '\n' + END).replace('\n', newline)
    if region.count(START) != region.count(END) or region.count(START) > 1:
        raise ValueError('Bloco da anotação inválido.')
    if START in region:
        region = re.sub(re.escape(START) + r'.*?' + re.escape(END), lambda _: block, region, count=1, flags=re.S)
    else:
        lines = region.splitlines(keepends=True)
        anchors = [i for i, line in enumerate(lines) if _target_of(line.strip(), scrap.parent, vault) == thought]
        if len(anchors) != 1:
            raise ValueError('Vínculo legado ambíguo.')
        begin = anchors[0]; end_index = begin + 1; seen = set()
        while end_index < len(lines):
            target = _target_of(lines[end_index].strip(), scrap.parent, vault)
            if target is None or target not in previous_targets or target in seen: break
            seen.add(target); end_index += 1
        lines[begin:end_index] = [block + newline]
        region = ''.join(lines)
    return text[:start] + region + text[stop:]


class ThoughtAnalyzer:
    def __init__(self, settings_store, jobs, client_factory=None):
        self.settings_store, self.jobs = settings_store, jobs
        self.client_factory = client_factory or CodexAnalysis
        from .speciality_dispatch import SubscriptionArbiter
        self.dispatch = SubscriptionArbiter(jobs.path) if hasattr(jobs, 'path') else None
        self.stop_event, self.wake_event = threading.Event(), threading.Event()
        self.thread = None
        self.lock = threading.Lock()
        self.on_update = lambda job_id: None
        self._last_vault = None
        self.interval = 30

    def settings(self):
        return self.settings_store.load() if hasattr(self.settings_store, 'load') else self.settings_store

    def backfill(self, vault):
        sources = self.jobs.analysis_sources(str(vault))
        if not sources:
            return
        paths = {}
        folder = vault / 'thoughts'
        if folder.is_dir() and not folder.is_symlink() and folder.resolve() == folder:
            for path in folder.glob('*.md'):
                if path.is_symlink() or not is_thought(path): continue
                try:
                    raw = path.read_text(encoding='utf-8-sig').replace('\r\n','\n')
                    meta = yaml.safe_load(raw[4:].partition('\n---\n')[0])
                    if isinstance(meta, dict) and meta.get('submission_id'):
                        paths.setdefault(str(meta['submission_id']), []).append(path.relative_to(vault).as_posix())
                except (OSError, UnicodeError, yaml.YAMLError): continue
        for sid, path, job_id in sources:
            matches = paths.get(sid, [])
            rel = path or (matches[0] if len(matches) == 1 else None)
            if rel: self.jobs.enqueue_analysis(sid, str(vault), rel, job_id)

    def start(self):
        if self.thread and self.thread.is_alive(): return
        self.stop_event.clear()
        try:
            vault = Path(self.settings().obsidian.vault_path).resolve(strict=True)
            self.jobs.recover_analysis(str(vault)); self.backfill(vault)
        except (OSError, ValueError): pass
        self.thread = threading.Thread(target=self._loop, name='thought-analysis', daemon=True)
        self.thread.start(); self.wake()

    def wake(self): self.wake_event.set()

    def _notify(self, job_id):
        if not job_id: return
        try: self.on_update(job_id)
        except Exception: logging.getLogger(__name__).warning('Analysis notification unavailable')

    def stop(self):
        self.stop_event.set(); self.wake_event.set()
        if self.thread: self.thread.join(timeout=2)

    def _loop(self):
        while not self.stop_event.is_set():
            self.wake_event.wait(self.interval); self.wake_event.clear()
            if self.stop_event.is_set(): break
            try:
                if self.settings().thought_analysis.model:
                    self.run_once()
            except Exception: pass

    def run_once(self):
        if not self.lock.acquire(blocking=False): return
        try:
            settings = self.settings(); vault = Path(settings.obsidian.vault_path).resolve(strict=True)
            if self._last_vault != str(vault):
                self.jobs.recover_analysis(str(vault)); self._last_vault = str(vault)
            self.backfill(vault)
            for row in self.jobs.pending_analysis(str(vault)):
                if self.stop_event.is_set(): break
                sid = row[0]
                self.jobs.set_analysis_status(sid, 'analyzing')
                self._notify(row[3])
                try:
                    self._analyze(row, settings, vault)
                    self.jobs.set_analysis_status(sid, 'completed')
                except Exception as exc:
                    logging.getLogger(__name__).info('Local analysis deferred: %s', type(exc).__name__)
                    self.jobs.set_analysis_status(sid, 'error', 'Análise pela assinatura indisponível ou edição concorrente; será tentada novamente.')
                self._notify(row[3])
        finally:
            self.lock.release()

    def _analyze(self, row, settings, vault):
        sid, stored_vault, rel, job_id, _, _ = row
        thought = vault / rel
        if stored_vault != str(vault) or thought.resolve(strict=True) != thought or not thought.is_relative_to(vault / 'thoughts'):
            raise ValueError('Cofre ou pensamento alterado.')
        before = thought.read_bytes(); text = before.decode('utf-8-sig')
        original_row = self.jobs.get_scrap_note(sid) if job_id else self.jobs.get_thought(sid)
        if not original_row: raise ValueError('Registro original indisponível.')
        original = original_row[2] if job_id else original_row[1]
        if any(mark in original for mark in (START, END, '<!-- brain-scrap:source ', '<!-- brain-scrap:analysis ')):
            raise ValueError('Marcador usado no texto do usuário.')
        owner = '<!-- brain-scrap:analysis ' + sid + ' -->'
        if text.count(owner) > 1:
            raise ValueError('Marcador de análise duplicado.')
        if START in text and END in text:
            existing = text.split(START, 1)[1].split(END, 1)[0].strip().replace('\r\n', '\n')
            owned = bool(existing.splitlines() and existing.splitlines()[0] == owner and text.count(owner) == 1)
            if not owned:
                expected = '\n'.join(resolve_links(vault, original)).strip()
                if owner in text or not expected or existing != expected:
                    raise ValueError('Bloco de origem ambíguo.')
        elif owner in text:
            raise ValueError('Marcador de análise fora do bloco.')
        body = _body(text, sid)
        if not body: raise ValueError('Pensamento vazio.')
        if job_id and text.count('<!-- brain-scrap:source ' + sid + ' -->') != 1:
            raise ValueError('Vínculo de origem indisponível.')
        scrap = None; scrap_before = None
        if job_id:
            job = self.jobs.get_job(job_id)
            if not job or not job.saved_path or job.storage_id != 'obsidian': raise ValueError('Scrap indisponível.')
            scrap = Path(job.saved_path)
            if scrap.resolve(strict=True) != scrap or not scrap.is_relative_to(vault) or is_thought(scrap): raise ValueError('Scrap inválido.')
            scrap_before = scrap.read_bytes()
        conf = settings.thought_analysis
        client = self.client_factory(conf.model)
        targets, names, all_names = _inventory(vault)
        candidates = _local_candidates(vault, body, targets, names)
        if self.dispatch:
            with self.dispatch.thought():
                proposed = client.analyze(body, [targets[path] for path in sorted(candidates)])
        else:
            proposed = client.analyze(body, [targets[path] for path in sorted(candidates)])
        roles = []
        for item in proposed['roles']:
            if not isinstance(item, dict) or item.get('role') not in ROLES or not _has_evidence(body, item.get('evidence')): continue
            evidence = _normalize_name(item['evidence'])
            if item['role'] == 'tarefa' and re.search(r'\b(conclui|concluid[ao]s?|finalizei|finalizad[ao]s?|terminei|ja fiz|ja realizei|foi feit[ao])\b', evidence): continue
            if item['role'] == 'decisão' and re.search(r'\b(a decidir|em aberto|nao (?:foi )?decidid[ao]|ainda nao (?:foi )?decidid[ao]|avaliar se)\b', evidence): continue
            if item['role'] not in roles: roles.append(item['role'])
        automatic = resolve_links(vault, body)
        explicit = resolve_links(vault, body, include_existing=True)
        selected = {_target_of(link, thought.parent, vault) for link in explicit}
        selected.discard(None)
        generated_targets = {_target_of(link, thought.parent, vault) for link in automatic}
        written_by_user = selected - generated_targets
        selected = set(written_by_user)
        for candidate in generated_targets:
            if candidate is None or not candidate.is_relative_to(vault): continue
            rel = candidate.relative_to(vault).as_posix()
            record = targets.get(rel)
            if not record: continue
            explicit_path = '/' in rel and re.search(r'(?<![\w/])' + re.escape(rel[:-3]) + r'(?:\.md)?(?![\w/])', body, re.I)
            explicit_alias = any(names.get(_normalize_name(alias)) == {rel} and re.search(r'(?<!\w)' + re.escape(alias) + r'(?!\w)', body, re.I) for alias in record['aliases'])
            if explicit_path or explicit_alias: selected.add(candidate)
        for item in proposed['links']:
            if not isinstance(item, dict) or item.get('path') not in candidates or not _has_evidence(body, item.get('evidence'), 8): continue
            path = item['path']; evidence = _normalize_name(item['evidence'])
            ambiguous = any(len(values) > 1 and path in values and re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', evidence) for name, values in names.items())
            candidate = (vault / path).resolve()
            if not ambiguous and candidate.is_relative_to(vault) and candidate.is_file():
                selected.add(candidate)
        future_targets = set()
        for item in proposed['themes']:
            if not isinstance(item, dict) or item.get('developed') is not True or not _has_evidence(body, item.get('evidence'), 20): continue
            name = str(item.get('name') or '').strip()
            if not 3 <= len(name) <= 80 or any(c in name for c in '/\\'): continue
            same = all_names.get(_normalize_name(name), set())
            if len(same) == 1:
                only = next(iter(same))
                if only in targets: selected.add((vault / only).resolve())
            elif (not same and len(item['evidence']) >= 80 and len(item['evidence'].split()) >= 10
                  and len(name.split()) >= 2):
                name_words = {w for w in _normalize_name(name).split() if len(w) >= 4}
                if name_words and any(len(name_words & set(_normalize_name(targets[p.relative_to(vault).as_posix()]['title'] + ' ' + targets[p.relative_to(vault).as_posix()]['excerpt']).split())) / len(name_words) >= .5
                                      for p in selected if p.is_relative_to(vault) and p.relative_to(vault).as_posix() in targets):
                    continue
                folder = vault / 'Temas'
                if folder.resolve() != folder or not folder.is_relative_to(vault): continue
                future = folder / (sanitize_title(name) + '.md')
                selected.add(future); future_targets.add(future)
        links = [_link(path, thought.parent, vault) for path in sorted(selected - written_by_user)]
        updated = _replace_thought_links(_update_frontmatter(text, roles), links, sid)
        scrap_updated = None
        if scrap is not None:
            relative_thought = _link(thought, scrap.parent, vault)
            scrap_links = [relative_thought] + [_link(path, scrap.parent, vault) for path in sorted(selected)]
            record = self.jobs.get_scrap_note(sid)
            if not record: raise ValueError('Registro da anotação indisponível.')
            previous_targets = {_target_of(link, thought.parent, vault) for link in resolve_links(vault, record[2], include_existing=True)}
            if START in text and END in text:
                prior_block = text.split(START, 1)[1].split(END, 1)[0]
                previous_targets.update(_target_of(line.strip(), thought.parent, vault) for line in prior_block.splitlines())
            scrap_updated = _replace_scrap_links(scrap_before.decode('utf-8-sig'), sid, scrap_links, scrap, thought, vault, previous_targets)
        with _vault_lock(vault):
            if self.stop_event.is_set():
                raise RuntimeError('Análise interrompida.')
            for target in selected:
                if target.resolve() != target or not target.resolve().is_relative_to(vault) or (target not in future_targets and not target.is_file()):
                    raise ValueError('Alvo alterado ou fora do cofre.')
            latest_settings = self.settings()
            if Path(latest_settings.obsidian.vault_path).resolve(strict=True) != vault:
                raise ValueError('O cofre selecionado mudou.')
            latest_conf = latest_settings.thought_analysis
            if latest_conf.model != conf.model:
                raise ValueError('O modelo selecionado mudou.')
            if thought.resolve(strict=True) != thought or thought.read_bytes() != before:
                raise ValueError('Pensamento alterado durante análise.')
            if scrap is not None:
                latest = self.jobs.get_job(job_id)
                if not latest or latest.saved_path != str(scrap) or scrap.resolve(strict=True) != scrap or scrap.read_bytes() != scrap_before:
                    raise ValueError('Scrap alterado durante análise.')
            thought_payload = (b'\xef\xbb\xbf' if before.startswith(b'\xef\xbb\xbf') else b'') + updated.encode('utf-8')
            _atomic_write(thought, thought_payload)
            if thought.read_bytes() != thought_payload:
                raise ValueError('Pensamento alterado após gravação.')
            if scrap is not None:
                latest = self.jobs.get_job(job_id)
                if (self.stop_event.is_set() or Path(self.settings().obsidian.vault_path).resolve(strict=True) != vault
                        or not latest or latest.saved_path != str(scrap) or scrap.resolve(strict=True) != scrap
                        or scrap.read_bytes() != scrap_before or thought.read_bytes() != thought_payload):
                    raise ValueError('Arquivos alterados durante a gravação.')
                scrap_payload = (b'\xef\xbb\xbf' if scrap_before.startswith(b'\xef\xbb\xbf') else b'') + scrap_updated.encode('utf-8')
                _atomic_write(scrap, scrap_payload)
                if scrap.read_bytes() != scrap_payload:
                    raise ValueError('Scrap alterado após gravação.')

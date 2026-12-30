"""Verified changes to managed Markdown and its local references."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import yaml
from urllib.parse import quote, unquote
from zipfile import ZipFile, ZIP_DEFLATED

from ..curation import Note, USER_NOTE_SECTION, dump, plain
from ..formatter.base import sanitize_user_note_markdown
from .obsidian import _vault_lock, _atomic_write, ObsidianVaultStorage, is_thought


def sync_entry(vault, path, meta, settings):
    name = path.relative_to(vault).with_suffix('').as_posix()
    link = f"obsidian://open?vault={quote(vault.name, safe='')}&file={quote(name, safe='')}"
    return path, link if settings.open_notification_link else None, meta


def register_test(settings, jobs, job_id, action, result):
    action, result = (' '.join(s.split()) for s in (action, result))
    if not action or not result:
        raise ValueError('Preencha a aplicação e o resultado.')
    vault = Path(settings.vault_path).resolve(strict=True)
    root = ObsidianVaultStorage(settings)._target(vault)
    with _vault_lock(vault):
        job = jobs.get_job(job_id)
        if not job or job.page_mode or job.status != 'completed' or not job.saved_path or job.storage_id != 'obsidian':
            raise ValueError('Captura indisponível.')
        path = Path(job.saved_path)
        if path.resolve() != path or not path.is_relative_to(root) or path.suffix.lower() != '.md':
            raise ValueError('Caminho de nota inválido.')
        before = path.read_bytes()
        text = before.decode('utf-8-sig').replace('\r\n', '\n')
        note = Note.parse(path, text)
        if not note or note.meta.get('brain_scrap') != 'curated':
            raise ValueError('Esta nota ainda não foi classificada.')
        now = datetime.now(timezone.utc).isoformat(timespec='seconds')
        note.meta.update(confianca='Testado por mim', testado_em=now, aplicacao=action, resultado=result)
        body = re.sub(r'(?m)^> \[!info\] (?:Pista|Relato) · ', '> [!info] Testado por mim · ', note.body, count=1)
        record = f'## Testado por mim · {now[:10]}\n\n**Aplicação**  \n{plain(action)}\n\n**Resultado**  \n{plain(result)}'
        updated = dump(note.meta, '\n\n'.join([body, record, note.appendix]))
        if path.read_bytes() != before:
            raise ValueError('Nota alterada durante o registro. Tente novamente.')
        _atomic_write(path, updated)
        try:
            jobs.sync_notes({path: sync_entry(vault, path, note.meta, settings)})
        except Exception:
            _atomic_write(path, before)
            raise
        return {'confianca': note.meta['confianca']}


def append_user_note(settings, note_path, user_note, submission_id=None, links=()) -> bool:
    """Append a formatted personal note to an existing Obsidian Markdown file without overwriting."""
    rendered = sanitize_user_note_markdown(user_note)
    if not rendered:
        return False
    vault = Path(settings.vault_path).resolve(strict=True)
    root = ObsidianVaultStorage(settings)._target(vault)
    with _vault_lock(vault):
        path = Path(note_path).resolve(strict=True)
        if not path.is_relative_to(root) or path.suffix.lower() != '.md':
            raise ValueError('Caminho de nota inválido.')
        before = path.read_bytes()
        newline = '\r\n' if b'\r\n' in before else '\n'
        bom = '\ufeff' if before.startswith(b'\xef\xbb\xbf') else ''
        text = before.decode('utf-8-sig').replace('\r\n', '\n')
        if submission_id:
            marker_id = '<!-- brain-scrap:note ' + submission_id + ' -->'
            if marker_id in text:
                return False
            rendered = marker_id + '\n' + rendered + ('\n\n<!-- brain-scrap:links:start -->\n' + '\n'.join(links) + '\n<!-- brain-scrap:links:end -->' if links else '')
        front_block = ''
        content = text
        if text.startswith('---\n'):
            front, sep, rest = text.partition('\n---\n')
            if sep:
                front_block = front + sep
                content = rest
        body, marker, appendix = content.partition('<details>')
        body = body.strip()
        appendix = (marker + appendix).strip() if marker else ''
        match = USER_NOTE_SECTION.search(body)
        if match:
            existing_section = match.group(0).rstrip()
            updated_section = existing_section + '\n\n' + rendered
            prefix = body[:match.start()].rstrip()
            tail = body[match.end():].lstrip('\n')
            new_body = '\n\n'.join(part for part in (prefix, updated_section, tail) if part)
        else:
            new_section = '## Nota pessoal\n\n' + rendered
            header, sep, rest = body.partition('\n## ')
            if sep:
                new_body = '\n\n'.join(part for part in (header.rstrip(), new_section, '## ' + rest.strip()) if part)
            elif body.startswith('## '):
                new_body = new_section + '\n\n' + body
            elif body:
                new_body = body.rstrip() + '\n\n' + new_section
            else:
                new_body = new_section
        assembled = '\n\n'.join(part for part in (new_body, appendix) if part)
        updated = (front_block + '\n' + assembled + '\n') if front_block else (assembled + '\n')
        payload = (bom + updated).replace('\n', newline).encode('utf-8')
        if path.read_bytes() != before:
            raise ValueError('Nota alterada durante a atualização. Tente novamente.')
        _atomic_write(path, payload)
        return True


def specialize(settings, jobs, root, folder, matches):
    """Move related managed siblings under the new niche, retaining stable wikilink names."""
    if not jobs or not settings.allow_new_categories or settings.note_layout != 'flat':
        return
    from ..curation import words
    from uuid import uuid4
    terms = set(words(folder.name))
    changes = []
    completed = {Path(j.saved_path) for j in jobs.list_jobs(limit=-1)
                 if j.saved_path and j.status == 'completed' and j.storage_id == 'obsidian'}
    for _, _, n in matches:
        if (n.path.parent != folder.parent or n.path not in completed or n.meta.get('brain_scrap') != 'curated'
                or not terms or not terms <= n.focus or (folder/n.path.name).exists()
                or 'brain-scrap:instagram' in n.appendix or n.meta.get('source_type') == 'instagram'):
            continue
        original = n.path.read_bytes()
        current = original.decode('utf-8-sig').replace('\r\n', '\n')
        parsed = Note.parse(n.path, current)
        if not parsed or parsed.meta != n.meta or parsed.raw != n.raw:
            continue
        parsed.meta['category'] = folder.relative_to(root).as_posix()
        content = dump(parsed.meta, current.partition('\n---\n')[2])
        changes.append((n.path, folder/n.path.name, original, content))
    if changes:
        vault = Path(settings.vault_path).resolve(strict=True)
        backups = vault / '.brain-scrap-backups'
        if backups.resolve() != backups:
            raise ValueError('Pasta de backup inválida')
        backups.mkdir(exist_ok=True)
        apply_batch(settings, jobs, changes, backups / f'nicho-{uuid4().hex}.zip')


_LINK_LINE = re.compile(r'^(\[(?:\\.|[^\]\\])*\])\(([^)]+)\)$')
_NOTE_MARKER = re.compile(r'(?m)^<!-- brain-scrap:note ([0-9a-f-]+) -->[ \t]*$')
_SOURCE_LINK = re.compile(r'(?m)^(<!-- brain-scrap:source ([0-9a-f-]+) -->[ \t]*\r?\n)([^\r\n]+)')


def _managed_target(line, parent, vault):
    line = line.strip()
    if line.startswith('[[') and line.endswith(']]'):
        raw = line[2:-2].split('|', 1)[0]
        if '#' in raw:
            return None
        candidate = vault / (raw + ('' if raw.lower().endswith('.md') else '.md'))
    else:
        match = _LINK_LINE.fullmatch(line)
        if not match or '://' in match.group(2):
            return None
        candidate = parent / unquote(match.group(2))
    candidate = candidate.resolve()
    return candidate if candidate.is_relative_to(vault) else None


def _link_to(path, origin, vault):
    relative = path.relative_to(vault).as_posix()
    if not re.search(r'[\[\]#|^]', relative):
        return '[[' + relative[:-3] + ']]'
    label = path.stem.replace('\\', r'\\').replace('[', r'\[').replace(']', r'\]')
    destination = os.path.relpath(path, origin).replace('\\', '/')
    return '[' + label + '](' + quote(destination, safe='/') + ')'


def _retarget_thought(text, thought, moves, vault):
    lines = text.splitlines()
    closing = next((i for i in range(1, len(lines)) if lines[i].strip() == '---'), None)
    meta = yaml.safe_load('\n'.join(lines[1:closing])) if closing is not None else {}
    sid = str(meta.get('submission_id', '')) if isinstance(meta, dict) else ''
    sources = [match for match in _SOURCE_LINK.finditer(text) if match.group(2) == sid]
    if len(sources) > 1:
        raise ValueError('Marcador de origem duplicado no pensamento.')
    def change(match):
        if match.group(2) != sid:
            return match.group(0)
        old = _managed_target(match.group(3), thought.parent, vault)
        if old not in moves:
            return match.group(0)
        return match.group(1) + _link_to(moves[old], thought.parent, vault)
    text = _SOURCE_LINK.sub(change, text)
    start = '<!-- brain-scrap:links:start -->'
    end = '<!-- brain-scrap:links:end -->'
    blocks = re.compile(r'(?ms)^(<!-- brain-scrap:links:start -->[ \t]*\r?\n)(.*?)(^<!-- brain-scrap:links:end -->[ \t]*(?=\r?$))')
    matches = list(blocks.finditer(text))
    if text.count(start) != len(matches) or text.count(end) != len(matches):
        raise ValueError('Bloco de vínculos gerenciados incompleto.')
    def update_block(match):
        lines = match.group(2).splitlines(keepends=True)
        for i, line in enumerate(lines):
            raw = line.rstrip('\r\n')
            target = _managed_target(raw, thought.parent, vault)
            if target in moves:
                lines[i] = _link_to(moves[target], thought.parent, vault) + line[len(raw):]
        return match.group(1) + ''.join(lines) + match.group(3)
    return blocks.sub(update_block, text)


def _rebase_note_links(content, old, new, vault, jobs):
    """Rebase bounded managed blocks and identify legacy runs from their stored submission."""
    from .personal_notes import resolve_links
    markers = list(_NOTE_MARKER.finditer(content))
    for marker in reversed(markers):
        start = marker.end()
        following = _NOTE_MARKER.search(content, start)
        end = following.start() if following else len(content)
        section = re.search(r'(?m)^## ', content[start:end])
        if section:
            end = min(end, start + section.start())
        region = content[start:end]
        lines = region.splitlines(keepends=True)
        open_marker, close_marker = '<!-- brain-scrap:links:start -->', '<!-- brain-scrap:links:end -->'
        opens, closes = region.count(open_marker), region.count(close_marker)
        if opens != closes or opens > 1 or (opens and region.index(open_marker) > region.index(close_marker)):
            raise ValueError('Bloco de vínculos gerenciados incompleto.')
        explicit = bool(opens)
        allowed = set()
        if not explicit:
            row = jobs.get_scrap_note(marker.group(1))
            if not row:
                raise ValueError('Registro da anotação gerenciada indisponível.')
            allowed = {_managed_target(link, vault / 'thoughts', vault)
                       for link in resolve_links(vault, row[2], include_existing=True)}
        in_links = False
        seen = set()
        for i, line in enumerate(lines):
            raw = line.rstrip('\r\n')
            if explicit:
                if raw == '<!-- brain-scrap:links:start -->':
                    in_links = True
                    continue
                if raw == '<!-- brain-scrap:links:end -->':
                    break
                if not in_links:
                    continue
            target = _managed_target(raw, old.parent, vault)
            if not explicit:
                if not in_links:
                    if target is None or not target.is_relative_to(vault / 'thoughts'):
                        continue
                    in_links = True
                    if target.is_file() and is_thought(target):
                        thought_text = target.read_text(encoding='utf-8-sig')
                        blocks = re.findall(r'(?ms)^<!-- brain-scrap:links:start -->[ \t]*\r?\n(.*?)^<!-- brain-scrap:links:end -->[ \t]*(?=\r?$)', thought_text)
                        if thought_text.count('<!-- brain-scrap:links:start -->') != len(blocks) or thought_text.count('<!-- brain-scrap:links:end -->') != len(blocks):
                            raise ValueError('Bloco de vínculos gerenciados incompleto.')
                        for block in blocks:
                            allowed.update(_managed_target(item, target.parent, vault) for item in block.splitlines())
                elif target is None or target not in allowed or target in seen:
                    break
            if target is None:
                if in_links and not explicit:
                    break
                continue
            seen.add(target)
            match = _LINK_LINE.fullmatch(raw)
            if match:
                href = os.path.relpath(target, new.parent).replace('\\', '/')
                ending = line[len(raw):]
                lines[i] = match.group(1) + '(' + quote(href, safe='/') + ')' + ending
        content = content[:start] + ''.join(lines) + content[end:]
    return content


def apply_batch(settings, jobs, changes, backup):
    """Caller holds the vault lock. Verify a complete backup before touching any note."""
    vault = Path(settings.vault_path).resolve(strict=True)
    root = ObsidianVaultStorage(settings)._target(vault)
    index_path = vault / '.brain-scrap-index.json'
    if index_path.is_symlink():
        raise ValueError('Invalid index')
    original_index = index_path.read_bytes() if index_path.exists() else None
    index = json.loads(original_index) if original_index else {}
    updates, originals, outputs = {}, {}, {}
    for old, new, original, content in changes:
        if any(not p.is_relative_to(root) or p.resolve() != p or p.suffix != '.md' for p in (old, new)):
            raise ValueError('Caminho inválido')
        if new in outputs or (old != new and new.exists()) or old.read_bytes() != original:
            raise ValueError(f'Conflito de arquivo em {new.name}')
        before = Note.parse(old, original.decode('utf-8-sig').replace('\r\n', '\n'))
        after = Note.parse(new, content)
        if not before or not after or before.raw != after.raw or before.meta['canonical_url'] != after.meta['canonical_url']:
            raise ValueError(f'Fonte alterada em {old.name}')
        if old.parent != new.parent and 'brain-scrap:instagram' in before.appendix:
            raise ValueError('Mantenha o carrossel com os anexos')
        originals[old] = original
        rebased = _rebase_note_links(content, old, new, vault, jobs)
        payload = rebased.replace('\n', '\r\n' if b'\r\n' in original else '\n').encode()
        if original.startswith(b'\xef\xbb\xbf') and not payload.startswith(b'\xef\xbb\xbf'):
            payload = b'\xef\xbb\xbf' + payload
        outputs[new] = payload
        updates[old] = sync_entry(vault, new, after.meta, settings)
    moves = {old: new for old, (new, _, _) in updates.items() if old != new}
    thoughts = vault / 'thoughts'
    if thoughts.exists():
        if thoughts.is_symlink() or thoughts.resolve() != thoughts:
            raise ValueError('Pasta de pensamentos inválida')
        for thought in thoughts.rglob('*.md'):
            if thought.is_symlink() or not thought.resolve().is_relative_to(thoughts) or not is_thought(thought):
                continue
            before = thought.read_bytes()
            text = before.decode('utf-8-sig')
            if not any(_managed_target(line, thought.parent, vault) in moves for line in text.splitlines()):
                continue
            updated = _retarget_thought(text, thought, moves, vault)
            if updated != text:
                if thought in originals or thought in outputs:
                    raise ValueError('Conflito em pensamento gerenciado')
                originals[thought] = before
                bom = b'\xef\xbb\xbf' if before.startswith(b'\xef\xbb\xbf') else b''
                outputs[thought] = bom + updated.encode('utf-8')
    history = jobs.list_jobs(limit=-1)
    # Recover a stale receipt only if its source URL and original filename both match.
    for job in history:
        if not job.saved_path or job.page_mode or job.storage_id != 'obsidian':
            continue
        stale = Path(job.saved_path)
        if stale in updates or stale.exists() or not stale.is_relative_to(root):
            continue
        found = [item for old, item in updates.items() if old.name == stale.name
                 and job.url in (item[2].get('url'), item[2]['canonical_url'])]
        if len(found) == 1:
            updates[stale] = found[0]
    for key, value in index.items():
        if vault / value in updates:
            index[key] = updates[vault / value][0].relative_to(vault).as_posix()
    with ZipFile(backup, 'x', ZIP_DEFLATED) as archive:
        for path, data in originals.items():
            archive.writestr(path.relative_to(vault).as_posix(), data)
        if original_index is not None:
            archive.writestr(index_path.name, original_index)
        archive.writestr('jobs.json', json.dumps([j.model_dump(mode='json') for j in history
                          if j.saved_path and Path(j.saved_path) in updates], ensure_ascii=False))
    with ZipFile(backup) as archive:
        if archive.testzip() or any(archive.read(p.relative_to(vault).as_posix()) != b for p, b in originals.items()):
            raise ValueError('Falha ao conferir backup')
    written, removed = [], []
    syncing = False
    try:
        for path, data in outputs.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            if (path.read_bytes() if path.exists() else None) != originals.get(path):
                raise ValueError('O destino mudou durante a curadoria.')
            written.append(path)
            _atomic_write(path, data)
            if path.read_bytes() != data:
                raise OSError('Falha ao verificar gravação')
        _atomic_write(index_path, json.dumps(index, ensure_ascii=False))
        for path in originals.keys() - outputs.keys():
            if path.read_bytes() != originals[path]:
                raise ValueError('Nota alterada durante a curadoria.')
            path.unlink()
            removed.append(path)
        syncing = True
        jobs.sync_notes(updates)
    except Exception:
        for path in removed:
            _atomic_write(path, originals[path])
        for path in written:
            if path in originals:
                _atomic_write(path, originals[path])
            elif path.exists() and path.read_bytes() == outputs[path]:
                path.unlink()
        if original_index is not None:
            _atomic_write(index_path, original_index)
        else:
            index_path.unlink(missing_ok=True)
        if syncing:
            jobs.restore_note_receipts(history, updates)
        raise

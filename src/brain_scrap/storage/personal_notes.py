"""Local persistence for standalone thoughts in the configured Obsidian vault."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import re
from urllib.parse import quote, unquote
from uuid import UUID

import yaml

from .obsidian import _vault_lock, sanitize_title


def is_project_or_topic(rel, parsed):
    """Require explicit project/topic typing, including a descriptive first heading."""
    meta = parsed.frontmatter
    category = ' '.join(str(meta.get(k, '')) for k in ('type', 'tipo', 'category', 'categoria', 'tags'))
    if any(term in (' '.join(rel.parts[:-1]) + ' ' + category).casefold() for term in ('projet', 'project', 'tema', 'topic')):
        return True
    return bool(re.match(r'^\s*#\s+(?:projeto|project|tema|topic)\b\s*[:—–-]?\s+\S', parsed.body, re.I))


def resolve_links(vault, body, include_existing=False):
    """Resolve only unambiguous names and aliases of project or topic notes."""
    from ..obsidian_rag import parse_markdown_note
    from ..speciality_privacy import allowed_source
    targets = {}
    names = {}
    for path in vault.rglob('*.md'):
        if path.is_symlink() or not path.resolve().is_relative_to(vault):
            continue
        rel = path.relative_to(vault)
        if any(part.startswith('.') for part in rel.parts) or rel.parts[0].casefold() == 'thoughts':
            continue
        if not allowed_source(vault, rel):
            continue
        try:
            parsed = parse_markdown_note(path.read_text(encoding='utf-8-sig'), path.stem)
        except (OSError, UnicodeError):
            continue
        if not is_project_or_topic(rel, parsed):
            continue
        key = rel.as_posix()
        targets[key] = path
        for name in {path.stem, parsed.title, *parsed.aliases}:
            if name and len(name.strip()) >= 2:
                names.setdefault(name.strip().casefold(), set()).add(key)
    found = set()
    # Explicit paths in user-authored links take precedence and are already present.
    link_pattern = r'\[\[([^\]#|]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]|\[[^\]]*\]\(([^)]+)\)'
    for match in re.finditer(link_pattern, body):
        value = unquote((match.group(1) or match.group(2)).strip())
        if match.group(2) and value.startswith('../'):
            value = value[3:]
        value = value.removesuffix('.md')
        for key in targets:
            if key[:-3].casefold() == value.casefold():
                found.add(key)
            elif '/' not in value and names.get(value.casefold()) == {key}:
                found.add(key)
    plain_body = re.sub(link_pattern, ' ', body)
    generated = set()
    for key in targets:
        if key not in found and re.search(r'(?<![\w/])' + re.escape(key[:-3]) + r'(?:\.md)?(?![\w/])', plain_body, re.I):
            generated.add(key)
    for name, candidates in names.items():
        if len(candidates) != 1 or not re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', plain_body, re.I):
            continue
        key = next(iter(candidates))
        if key not in found:
            generated.add(key)
    links = []
    for key in sorted(generated | found if include_existing else generated):
        if re.search(r'[\[\]#|^]', key):
            links.append('[' + targets[key].stem.replace(']', r'\]') + '](' + quote('../' + key, safe='/') + ')')
        else:
            links.append('[[' + key[:-3] + ']]')
    return links


def save_thought(settings, submission_id: str, body: str, title: str = ''):
    """Create one thought per submission, returning its path and whether it was created."""
    submission_id = str(UUID(submission_id))
    if not body.strip():
        raise ValueError('Escreva uma nota antes de salvar.')
    vault = Path(settings.vault_path).resolve(strict=True)
    if not vault.is_dir():
        raise ValueError('Cofre indisponível.')
    folder = vault / 'thoughts'
    digest = hashlib.sha256(json.dumps([body, title], ensure_ascii=False).encode()).hexdigest()
    with _vault_lock(vault):
        if folder.is_symlink() or folder.resolve() != folder:
            raise ValueError('A pasta thoughts deve ficar dentro do cofre.')
        folder.mkdir(exist_ok=True)
        for path in folder.glob('*.md'):
            if path.is_symlink():
                continue
            try:
                text = path.read_text(encoding='utf-8-sig')
                if not text.startswith('---\n'):
                    continue
                front = text[4:].split('\n---\n', 1)[0]
                meta = yaml.safe_load(front)
                if isinstance(meta, dict) and meta.get('brain_scrap') == 'thought' and meta.get('submission_id') == submission_id:
                    if meta.get('submission_hash') != digest:
                        raise ValueError('Identificador já usado para outro conteúdo.')
                    return path, False
            except (UnicodeError, yaml.YAMLError):
                continue
        name = sanitize_title(title.strip() or next(line.strip() for line in body.splitlines() if line.strip()))[:100].rstrip(' .') or 'Pensamento'
        meta = {'brain_scrap': 'thought', 'submission_id': submission_id, 'submission_hash': digest, 'papeis': []}
        links = resolve_links(vault, body)
        managed = ('\n\n<!-- brain-scrap:links:start -->\n<!-- brain-scrap:analysis ' + submission_id + ' -->\n' + '\n'.join(links) + '\n<!-- brain-scrap:links:end -->') if links else ''
        payload = ('---\n' + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + '---\n\n' + body + managed + '\n').encode('utf-8')
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
                temp = Path(stream.name)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            n = 1
            while True:
                target = folder / (name + (f' ({n})' if n > 1 else '') + '.md')
                try:
                    os.link(temp, target)
                    break
                except FileExistsError:
                    n += 1
            return target, True
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

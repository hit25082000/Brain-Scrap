"""Policy shared by vault readers and the Speciality Audition writer."""
import os
import posixpath
import re
from pathlib import Path
from urllib.parse import unquote

import yaml

ROOT = 'Speciality Audition'
MARKER = 'speciality-audition'
POLICY_VERSION = '2'
_MARKER = re.compile(r'''(?im)^brain_scrap\s*:\s*['"]?speciality-audition(?:['"]|\s|$)''')
_LINK = re.compile(r'!?\[\[([^|\]#]+)(?:[#|][^\]]*)?\]\]|!?\[[^\]\n]*\]\(([^)\n]+)\)')


def reserved_path(relative):
    parts = str(relative).replace('\\', '/').split('/')
    return any(part.casefold() == ROOT.casefold() for part in parts)


def generated(relative, text):
    return reserved_path(relative) or bool(_MARKER.search(text))


def _link_path(value):
    return unquote(value).split('#', 1)[0].replace('\\', '/').strip()


def _normal(value):
    return value.casefold().removesuffix('.md')


def restricted_link(raw, targets=(), origin=''):
    path = _link_path(raw)
    nearby = posixpath.normpath(posixpath.join(posixpath.dirname(origin), path))
    return reserved_path(path) or _normal(path) in targets or _normal(nearby) in targets


def without_generated_links(text, targets=(), origin=''):
    return _LINK.sub(lambda match: '' if restricted_link(match[1] or match[2], targets, origin)
                     else match[0], text)


def generated_link_targets(vault):
    """Find link names for generated Markdown even when moved outside its folder."""
    targets = set()
    vault = Path(vault).resolve()
    for folder, dirs, files in os.walk(vault):
        parent = Path(folder)
        dirs[:] = [name for name in dirs if not name.startswith('.') and name != 'node_modules'
                   and not (parent / name).is_symlink() and (parent / name).resolve() == parent / name]
        for name in files:
            path = parent / name
            if path.suffix.casefold() != '.md' or name.startswith('.') or path.is_symlink():
                continue
            relative = path.relative_to(vault).as_posix()
            try:
                if path.resolve(strict=True) != path:
                    continue
                with path.open(encoding='utf-8-sig', errors='replace') as stream:
                    prefix = stream.read(65536)
            except OSError:
                continue
            if not generated(relative, prefix):
                continue
            targets.update((_normal(relative), _normal(path.stem)))
            lines = prefix.splitlines()
            if lines and lines[0].strip() == '---' and '---' in lines[1:]:
                try:
                    frontmatter = yaml.safe_load('\n'.join(lines[1:lines.index('---', 1)]))
                except yaml.YAMLError:
                    frontmatter = None
                if isinstance(frontmatter, dict):
                    for key in ('title', 'aliases', 'alias'):
                        values = frontmatter.get(key, [])
                        for value in values if isinstance(values, list) else [values]:
                            if isinstance(value, str):
                                targets.add(_normal(value.strip()))
            heading = re.search(r'(?m)^#\s+([^#\n]+)', prefix)
            if heading:
                targets.add(_normal(heading[1].strip()))
    return targets


def allowed_source(vault, relative):
    """Fail closed for missing, replaced and redirected paths."""
    if reserved_path(relative):
        return False
    try:
        vault = Path(vault).resolve(strict=True)
        path = vault / relative
        if path.resolve(strict=True) != path.absolute() or not path.is_relative_to(vault):
            return False
        with path.open(encoding='utf-8-sig', errors='replace') as handle:
            return not generated(relative, handle.read(65536))
    except (OSError, UnicodeError, ValueError):
        return False

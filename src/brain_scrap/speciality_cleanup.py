"""Evidence for reversible, owner-performed Obsidian moves."""
from collections import defaultdict
import os
from pathlib import Path
import posixpath
import re
from urllib.parse import unquote

from .speciality_proposals import candidate_id
from .speciality_reference import ARCHIVE, MAX_NOTE, digest, inside


def cleanup_candidates(sources):
    groups = defaultdict(list)
    for source in sources.values():
        groups[source['body_id']].append(source)
    candidates = []
    for group in groups.values():
        group.sort(key=lambda source: (not source['protected'], source['path']))
        keeper = group[0]
        for source in group[1:]:
            candidates.append(_candidate(source, keeper, 'O conteúdo disponível repete a outra nota.'))
        if not keeper['items'] or all(item['kind'] == 'Pista parcial' for item in keeper['items']):
            candidates.append(_candidate(keeper, None, 'Sem técnica verificável ou captura parcial. Leia antes de decidir.'))
    return candidates


def _candidate(source, keeper, reason):
    path = source['path']
    return {'id': candidate_id(['cleanup', path, source['revision'], keeper and keeper['path']]),
            'kind': 'cleanup', 'path': path, 'name': source['title'], 'revision': source['revision'],
            'destination': ARCHIVE + '/' + path,
            'alternative': keeper and keeper['path'], 'alternative_revision': keeper and keeper['revision'],
            'protected': source['protected'], 'eligible': bool(keeper and not source['protected']),
            'unique': [] if keeper else source['items'][:3], 'reason': reason}


def _graph(vault):
    from .obsidian_rag import parse_markdown_note, extract_note_links

    issues, notes = [], {}
    def error(_):
        issues.append('Há pasta do cofre que não pôde ser lida.')

    for folder, dirs, files in os.walk(vault, onerror=error):
        parent = Path(folder)
        dirs[:] = [name for name in dirs if not name.startswith('.')]
        for name in dirs[:]:
            if (parent / name).resolve() != parent / name:
                dirs.remove(name)
                issues.append('Há pasta redirecionada no cofre.')
        for filename in files:
            if not filename.lower().endswith('.md') or filename.startswith('.'):
                continue
            rel = (parent / filename).relative_to(vault).as_posix()
            try:
                path = inside(vault, rel, exists=True)
                with path.open('rb') as stream:
                    data = stream.read(MAX_NOTE + 1)
                if len(data) > MAX_NOTE:
                    raise ValueError
                text = data.decode('utf-8-sig')
                parsed = parse_markdown_note(text, path.stem)
                links = extract_note_links(parsed.body, frontmatter=parsed.frontmatter)
                # A publisher's collapsible content can also be present in its data block.
                raw_links = re.findall(r'"path"\s*:\s*"([^"]+\.md)"', text) if 'brain_scrap: speciality-audition' in text else []
                targets = [(link.target_raw, link.heading) for link in links]
                targets.extend((link, '') for link in raw_links)
                notes[rel] = {'digest': digest(data), 'targets': targets, 'anchors': _anchors(parsed.body),
                              'names': {path.stem, parsed.title, *parsed.aliases}}
            except (OSError, ValueError):
                issues.append(f'Leitura incompleta de {rel}.')
    return notes, issues


def _anchors(text):
    labels = defaultdict(int)
    fence = None
    for line in text.splitlines():
        marker = re.match(r'^\s*([`~])\1{2,}', line)
        if marker:
            if not fence:
                fence = marker[1]
            elif fence == marker[1]:
                fence = None
            continue
        if fence:
            continue
        heading = re.match(r'^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$', line)
        block = re.search(r'(?:^|\s)(\^[A-Za-z0-9-]+)\s*$', line)
        for match in (heading, block):
            if match:
                labels[_fragment(match[1])] += 1
    return labels


def _fragment(value):
    return ' '.join(unquote(value).casefold().split())


def _name(target):
    return unquote(target).replace('\\', '/').casefold().removesuffix('.md')


def _possible(origin, target, notes):
    needle = _name(target)
    exact = {needle, _name(posixpath.normpath(posixpath.join(posixpath.dirname(origin), target)))}
    found = {path for path in notes if _name(path) in exact}
    if not found and '/' not in needle:
        found = {path for path, note in notes.items() if needle in {_name(name) for name in note['names']}}
    return sorted(found)


def assess_move(vault, origin, destination, revision, mode, baseline=None):
    notes, issues = _graph(vault)
    observed = origin if mode == 'prepare' else destination
    absent = destination if mode == 'prepare' else origin
    source = notes.get(observed)
    if not source or source['digest'] != revision or absent in notes:
        issues.append('Revisão, origem ou destino divergem da proposta.')
        return {'issues': issues, 'outgoing': []}

    def outgoing(path):
        result = []
        for raw, heading in notes[path]['targets']:
            targets = _possible(path, raw, notes)
            if heading:
                targets = [target for target in targets if notes[target]['anchors'][_fragment(heading)] == 1]
            result.append([raw, heading, targets])
        return result

    known_names = {_name(name) for name in source['names']} | {_name(Path(origin).stem)}
    for path, item in notes.items():
        if path == observed:
            continue
        for raw, heading in item['targets']:
            target = _name(raw)
            possible = _possible(path, raw, notes)
            old_name = (target == _name(origin) or target in known_names or
                        _name(posixpath.normpath(posixpath.join(posixpath.dirname(path), raw))) == _name(origin))
            if mode == 'prepare' and (origin in possible or old_name):
                issues.append(f'Vínculo de {path} para {raw} protege a fonte.')
            elif mode == 'verify' and old_name and possible != [destination]:
                issues.append(f'Verifique o vínculo em {path} para {raw}.')
            elif (mode == 'verify' and destination in possible and
                  (possible != [destination] or heading and source['anchors'][_fragment(heading)] != 1)):
                issues.append(f'Verifique o vínculo em {path} para {raw}#{heading}.')
    links = outgoing(observed)
    if mode == 'verify' and baseline is not None and baseline != links:
        issues.append('A mudança alterou a resolução dos vínculos que saem da nota.')
    return {'issues': sorted(set(issues)), 'outgoing': links}

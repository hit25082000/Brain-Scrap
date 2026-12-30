"""Local reading and decisions about the library. Source files are read only."""
from collections import Counter, defaultdict
from pathlib import PurePosixPath
import re
import yaml

from .speciality_proposals import candidate_id
from .speciality_recovery import normalized, passage
from .speciality_reference import MAX_NOTE, SYNTHESES, SYNTHESIS_TYPE, inside, passage_id
from .storage.obsidian import WEB_REFERENCES


UNCATEGORIZED = 'Sem categoria'
DEFAULT_RULES = {'duplicates': True, 'weak': True, 'empty': True, 'labels': []}
CAUTION = re.compile(r'\b(?:evite|exceto|exceção|não (?:use|faça|aplique|aumente|se aplica)|'
                     r'somente se|apenas se|a menos que|salvo se|cuidado)\b', re.I)


def folder_category(source, root):
    parent = PurePosixPath(source['path']).parent
    if root and parent.is_relative_to(root):
        parent = parent.relative_to(root)
    if not parent.parts:
        return UNCATEGORIZED
    if parent.parts[0] == WEB_REFERENCES:
        return WEB_REFERENCES
    return parent.as_posix()


def category_of(source, root):
    category = source.get('category', '').replace('\\', '/').strip('/')
    return category or folder_category(source, root)


def category_id(name):
    return candidate_id(['category', name.casefold()])


def category_names(books):
    return {normalized(part) for book in books for part in (book['name'], book['name'].rsplit('/', 1)[-1])}


def organization(sources, root, rules, mode):
    """A rule wins over a topical match. An ambiguous match keeps the original category."""
    original = {path: category_of(source, root) for path, source in sources.items()}
    if mode == 'folder':
        return {path: folder_category(source, root) for path, source in sources.items()}
    if mode == 'category':
        return original
    categories = {name for name in original.values() if name not in (UNCATEGORIZED, WEB_REFERENCES, 'General')}
    labels = {name: normalized(name.rsplit('/', 1)[-1]) for name in categories}
    rules = [(row['category'], [normalized(term) for term in row['terms']]) for row in rules['labels']]
    groups = {}
    for path, source in sources.items():
        title = ' ' + normalized(' '.join([source['title'], *source.get('tags', [])])) + ' '
        summary = ' '.join(i['quote'] for i in source.get('reading', []) if i['section'] == 'Resumo')
        text = title + normalized(summary) + ' '
        chosen = next((name for name, terms in rules if any(' ' + term + ' ' in text for term in terms)), None)
        matches = [name for name, word in labels.items() if word and ' ' + word + ' ' in title]
        if not chosen and len(matches) == 1 and original[path] != WEB_REFERENCES:
            chosen = matches[0]
        groups[path] = chosen or original[path]
    return groups


def _review_candidates(sources, rules):
    """Only identical source text is a duplicate. Weak evidence always needs a decision."""
    groups = defaultdict(list)
    for source in sources.values():
        if source['items']:
            groups[source.get('original_id') or source['body_id']].append(source)
    duplicates = {}
    if rules['duplicates']:
        for group in groups.values():
            group.sort(key=lambda item: (not item.get('personal'), item['path']))
            for copy in group[1:]:
                duplicates[copy['path']] = group[0]
    for path, source in sources.items():
        other = duplicates.get(path)
        if other:
            reason = 'duplicate'
        elif not source['items'] and rules['empty']:
            reason = 'empty'
        elif rules['weak'] and (source.get('signal') == 'Possível ruído' or source.get('partial')):
            reason = 'weak'
        else:
            continue
        yield {
            'id': candidate_id([path, source['revision'], reason, other and other['revision']]),
            'path': path, 'revision': source['revision'], 'name': source['title'],
            'reason': reason, 'personal': source.get('personal', False),
            'alternative': other and other['path'], 'alternative_revision': other and other['revision'],
            'alternative_name': other and other['title'], 'passages': len(source['items']),
        }


def _counts():
    return {'notes': 0, 'passages': 0, 'repeated': 0, 'removed': 0,
            'removed_redundant': 0, 'removed_passages': 0, 'removed_redundant_passages': 0}


def catalog(sources, root, rules, state):
    """Build a small, consistent snapshot for the shelf, the review queue and its counters."""
    groups = {p: state['groups'].get(p, category_of(s, root)) for p, s in sources.items()}
    decisions = {p: item for p, item in state['decisions'].items()
                 if p in sources and sources[p]['revision'] == item['revision']
                 and (not item['alternative'] or sources.get(item['alternative'], {}).get('revision')
                      == item['alternative_revision'])}
    removed = {p for p, item in decisions.items() if item['state'] == 'removed'}
    active = {p: s for p, s in sources.items() if p not in removed}
    pending = [{**item, 'category': groups[item['path']]} for item in _review_candidates(active, rules)
               if item['path'] not in decisions]
    pending.sort(key=lambda item: (item['reason'] != 'duplicate', item['reason'] != 'empty', item['name'].casefold()))
    categories = {}
    seen = defaultdict(set)
    for path, source in sources.items():
        name = groups[path]
        counts = categories.setdefault(name, _counts())
        amount = len(source['items'])
        if path in removed:
            counts['removed'] += 1
            counts['removed_passages'] += amount
            if decisions[path]['reason'] == 'duplicate':
                counts['removed_redundant'] += 1
                counts['removed_redundant_passages'] += amount
            continue
        counts['notes'] += 1
        counts['passages'] += amount
        for item in source['items']:
            seen[name].add(passage_id(item['quote']))
    totals = _counts()
    books = []
    for name, counts in sorted(categories.items(), key=lambda row: row[0].casefold()):
        counts['repeated'] = counts['passages'] - len(seen[name])
        books.append({'id': category_id(name), 'name': name, 'state': 'category', **counts})
        for key in totals:
            totals[key] += counts[key]
    return {
        **state, 'groups': groups, 'decisions': decisions, 'pending': pending, 'books': books,
        'totals': totals, 'revision': state['revision'] + 1,
        'versions': {p: s['revision'] for p, s in sources.items()},
    }


def category_synthesis(vault, name, sources, exclusions):
    """Read the published specialty only while its entire set of source revisions matches."""
    relative = PurePosixPath(SYNTHESES, name + '.md')
    if (relative.parts[0] != SYNTHESES or '..' in relative.parts or '\\' in name or ':' in name
            or any(part.startswith('.') for part in relative.parts)):
        return None
    key = relative.as_posix().casefold()
    if any(key == folder.casefold() or key.startswith(folder.casefold() + '/') for folder in exclusions):
        return None
    try:
        path = inside(vault, relative, exists=True)
        if not path.is_file() or path.stat().st_size > MAX_NOTE:
            return None
        raw = path.read_bytes()
        if len(raw) > MAX_NOTE:
            return None
        start, header, body = raw.decode('utf-8-sig').split('---', 2)
        meta = yaml.safe_load(header)
        if (start or not isinstance(meta, dict) or meta.get('tipo_de_nota') != SYNTHESIS_TYPE
                or meta.get('category') != name or meta.get('especialidade') != name):
            return None
    except (OSError, ValueError, yaml.YAMLError):
        return None
    versions = {source['path']: source['revision'] for source in sources}
    if not versions or meta.get('fontes') != versions:
        return []
    paths = {path.removesuffix('.md'): path for path in versions}
    sections = []
    cited = set()
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith('# '):
            continue
        if line.startswith('## '):
            sections.append({'title': line[3:], 'lines': [], 'sources': []})
        elif not sections:
            return []
        elif line.startswith('[['):
            for link in line.split(' · '):
                if not link.startswith('[[') or not link.endswith(']]') or link[2:-2] not in paths:
                    return []
                path = paths[link[2:-2]]
                sections[-1]['sources'].append(path)
                cited.add(path)
        else:
            sections[-1]['lines'].append(line)
    if cited != versions.keys() or any(not s['lines'] or not s['sources'] for s in sections):
        return []
    return sections


def highlights_for(source):
    """Use the note's own sections. Do not turn a generated summary into a source quotation."""
    reading = source.get('reading', [])
    items = reading or source['items']
    chosen = {}
    for item in items:
        heading = item['section']
        if heading in ('Quando ele não se aplica', 'Erros comuns ao usar') or CAUTION.search(item['quote']):
            key = 'Cuidados'
        elif heading == 'Quando ele ajuda':
            key = 'Quando usar'
        elif heading in ('Resumo', 'Sobre o modelo', 'Ideias principais', 'Nota pessoal', 'Testado por mim'):
            key = 'Ideia principal'
        elif heading in ('Como conduzir', 'Ações práticas') or item['kind'] == 'Técnica':
            key = 'Como aplicar'
        else:
            continue
        chosen.setdefault(key, item)
    if not chosen and items:
        chosen['Trecho'] = items[0]
    if 'Cuidados' not in chosen and reading:
        caution = next((item for item in source['items'] if CAUTION.search(item['quote'])), None)
        if caution:
            chosen['Cuidados'] = caution
    return chosen


def reading(sources):
    """Keep each distinct passage once, retaining the original notes and their links."""
    occurrences = Counter(passage_id(item['quote']) for s in sources for item in s['items'])
    entries, highlights, cards = {}, defaultdict(list), []
    shown = set()
    for source in sources:
        chosen = highlights_for(source)
        for group, item in chosen.items():
            hit = passage(source, item, group=group)
            hit['title'] = source['title']
            highlights[group].append(hit)
        representative = next((item for item in chosen.values()
                               if occurrences[passage_id(item['quote'])] <= 1 and item['quote'] not in shown), None)
        if representative:
            shown.add(representative['quote'])
        cards.append({'title': source['title'], 'path': source['path'], 'revision': source['revision'],
                      'excerpt': representative['quote'] if representative else '',
                      'passages': len(source['items']), 'signal': source.get('signal')})
        for item in source['items']:
            identity = passage_id(item['quote'])
            if identity not in entries:
                entries[identity] = {**passage(source, item), 'title': source['title'],
                                     'occurrences': occurrences[identity]}
            else:
                entries[identity].setdefault('repeated_in', []).append({
                    'title': source['title'], 'path': source['path'], 'revision': source['revision'], 'line': item['line'],
                })
    featured, used = [], set()
    for name in ('Ideia principal', 'Quando usar', 'Como aplicar', 'Cuidados', 'Trecho'):
        options = sorted(highlights[name], key=lambda hit: (occurrences[hit['id']] > 1, hit['path'] in used))
        if options:
            hit = options[0]
            featured.append(hit)
            used.add(hit['path'])
    return list(entries.values()), featured, cards

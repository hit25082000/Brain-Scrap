"""Evidence-backed discovery from local passages and optional Codex classifications."""
from collections import Counter, defaultdict
from pathlib import PurePosixPath
import re

from .speciality_clusters import cluster_passages
from .speciality_proposals import candidate_id, label, topic_items
from .speciality_recovery import linked_paths, normalized, passage
from .speciality_reference import evidential


SOL = 'gpt-6.2-sol'
BATCH_SIZE = 24
ENTRY = {'type': 'object', 'additionalProperties': False,
         'required': ['id', 'theme', 'subtopic'], 'properties': {
             'id': {'type': 'integer'}, 'theme': {'type': 'string'}, 'subtopic': {'type': 'string'}}}
SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['classifications'],
          'properties': {'classifications': {'type': 'array', 'items': ENTRY}}}


def candidates(sources):
    unique = {}
    cohorts = Counter(PurePosixPath(path).parent for path in sources)
    for path, source in sorted(sources.items(), key=lambda pair: (-cohorts[PurePosixPath(pair[0]).parent], pair[0])):
        for item in source['items']:
            if not evidential(item):
                continue
            hit = passage(source, item)
            unique.setdefault(hit['id'], hit)
    return list(unique.values())


def labels_for(response, offered):
    values = response.get('classifications') if isinstance(response, dict) else None
    if not isinstance(values, list) or len(values) > len(offered) * 2:
        raise ValueError('Classificação fora do contrato.')
    results = []
    seen = set()
    for item in values:
        index = item.get('id') if isinstance(item, dict) else None
        if type(index) is not int or not 1 <= index <= len(offered):
            raise ValueError('Identificador de evidência fora do lote.')
        theme, subtopic = item.get('theme'), item.get('subtopic')
        if not all(isinstance(value, str) and 2 <= len(label(value)) <= 72 for value in (theme, subtopic)):
            raise ValueError('Tema ou subtópico inválido.')
        hit = offered[index - 1]
        key = (hit['id'], normalized(theme), normalized(subtopic))
        if key not in seen:
            seen.add(key)
            results.append({'id': hit['id'], 'theme': ' '.join(theme.split()), 'subtopic': ' '.join(subtopic.split())})
    return results


def discovered(sources, topics, classical, classifications=()):
    prior = {normalized(record['name']) for record in [*topics, *classical] if record.get('kind', 'topic') == 'topic'}
    grouped = defaultdict(dict)
    display_names = {}
    items = candidates(sources)
    by_id = {item['id']: item for item in items}

    def add(theme, subtopic, item, provider):
        key = normalized(theme)
        if key in prior:
            return
        display_names.setdefault(key, theme)
        grouped[key].setdefault(item['id'], {**item, 'heading': subtopic, 'provider': provider})

    patterns = {}
    for item in items:
        # Repeated templates differing only by an ordinal are not independent
        # support for a new subject. Their literal passages remain searchable.
        signature = re.sub(r'\b\d+\b', '#', normalized(item['quote']))
        patterns.setdefault(signature, item)
    for theme, entries in cluster_passages(list(patterns.values())):
        for item, subtopic in entries:
            add(theme, subtopic, item, 'local')

    assignments = defaultdict(list)
    for classification in classifications:
        if item := by_id.get(classification['id']):
            assignments[classification['theme']].append((item, classification['subtopic']))
    for theme, entries in assignments.items():
        supports = {item['id'] for item, _ in entries}
        overlap = [(len(supports & group.keys()), key) for key, group in grouped.items()]
        common, matched = max(overlap, default=(0, ''))
        if common >= 2 and common >= .6 * min(len(supports), len(grouped[matched])):
            theme = display_names[matched]
        for item, subtopic in entries:
            add(theme, subtopic, item, SOL)
            key = normalized(theme)
            if item['id'] in grouped[key]:
                grouped[key][item['id']]['provider'] = SOL

    known = [{item['id'] for item in topic_items(sources, topic)} for topic in topics]
    known.extend({item['id'] for item in proposal.get('items', proposal.get('examples', []))}
                 for proposal in classical if proposal['kind'] == 'topic')
    results = []
    for theme, entries in sorted(grouped.items(), key=lambda pair: (-len(pair[1]), pair[0])):
        found = list(entries.values())
        distinct = {item['source_id'] for item in found}
        headings = sorted({item['heading'] for item in found})
        if len(distinct) < 4 or len(headings) < 2 or any(set(entries) <= covered for covered in known):
            continue
        name = display_names[theme]
        evaluated = any(item['provider'] == SOL for item in found)
        results.append({'id': candidate_id(['library', theme]), 'kind': 'topic', 'name': name,
                        'library': True, 'pinned': sorted({item['path'] for item in found}), 'terms': [name],
                        'sources': len(distinct), 'headings': headings, 'examples': found[:4], 'items': found,
                        'provider': SOL if evaluated else 'local',
                        'reason': 'Passagens de fontes independentes sustentam os subtópicos.'})
        known.append(set(entries))
    return results


def connections(sources, entries, collection, identity):
    active = {item['path'] for item in entries}
    active_passages = {normalized(item['quote']): item for item in entries if item.get('quote')}
    linked = {target: path for path in sorted(active) if path in sources
              for target in linked_paths(sources, sources[path])}
    edges = []
    for book, evidence in collection:
        if book['id'] == identity:
            continue
        for item in evidence:
            target = item['path']
            if target in linked and target not in active:
                edges.append({'id': book['id'], 'name': book['name'],
                              'reason': 'Uma fonte referencia uma nota que sustenta este outro tema.',
                              'sources': [linked[target], target]})
                break
            shared = active_passages.get(normalized(item.get('quote', '')))
            if shared and shared['path'] == target and (item.get('provider') == SOL or shared.get('provider') == SOL):
                edges.append({'id': book['id'], 'name': book['name'],
                              'reason': 'Uma passagem foi classificada como evidência dos dois temas.',
                              'sources': [target]})
                break
    return edges

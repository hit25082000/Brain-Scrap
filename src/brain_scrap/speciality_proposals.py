"""Deterministic topic discovery and division from grounded evidence."""
from collections import defaultdict
import json
import re

from .speciality_reference import digest, reference_items
from .speciality_recovery import recover


def label(value):
    return ' '.join(re.findall(r'\w+', value.casefold()))


def candidate_id(value):
    return digest(json.dumps(value, ensure_ascii=False, sort_keys=True))[:32]


def topic_items(sources, topic):
    retrieve = recover if topic.get('library') else reference_items
    items = retrieve(sources, topic['name'], topic['terms'], topic['pinned'])
    if topic.get('section'):
        items = [item for item in items if label(item['heading']) == label(topic['section'])]
    return items


def topic_proposals(sources, topics):
    known = {label(topic['name']) for topic in topics}
    covered = [
        {(item['id'], item['source_id']) for item in topic_items(sources, topic)}
        for topic in topics
    ]
    clusters = defaultdict(list)
    names = {}
    general = {'estudos', 'aprendizado', 'inbox', 'notas', 'referências', 'scraps', 'domain', 'geral'}
    for source in sources.values():
        if source['items']:
            for theme in source.get('themes', [source['title']]):
                normalized = label(theme)
                if normalized and normalized not in general:
                    clusters[normalized].append(source)
                    names.setdefault(normalized, theme)
    proposals = []
    for name, group in sorted(clusters.items()):
        if not name or name in known or len({source['body_id'] for source in group}) < 4:
            continue
        paths = [source['path'] for source in group]
        source_map = {path: sources[path] for path in paths}
        title = names[name]
        entries = reference_items(source_map, title, [], paths)
        distinct = {item['source_id'] for item in entries if item['kind'] != 'Pista parcial'}
        headings = sorted({item['heading'] for item in entries if label(item['heading']) not in (name, 'geral')
                           and item['kind'] != 'Pista parcial'})
        if len(distinct) < 4 or len(headings) < 2:
            continue
        evidence = {(item['id'], item['source_id']) for item in entries if item['kind'] != 'Pista parcial'}
        if any(evidence <= existing for existing in covered):
            continue
        proposal = {'kind': 'topic', 'name': title, 'sources': len(distinct), 'headings': headings,
                    'pinned': paths, 'terms': [title],
                    'related': sorted(topic['name'] for topic in topics
                                      if label(topic['name']) in {label(heading) for heading in headings}),
                    'examples': entries[:4], 'reason': 'Fontes distintas com técnicas em vários subtópicos.'}
        proposals.append({**proposal, 'id': candidate_id([name, sorted(distinct), headings])})
    for topic in topics:
        if topic.get('parent'):
            continue
        items = [item for item in topic_items(sources, topic) if item['kind'] != 'Pista parcial']
        groups = defaultdict(list)
        for item in items:
            if label(item['heading']) not in (label(topic['name']), 'geral'):
                groups[item['heading']].append(item)
        eligible = [{'heading': heading, 'items': entries, 'sources': len({item['source_id'] for item in entries})}
                    for heading, entries in sorted(groups.items())
                    if len(entries) >= 4 and len({item['source_id'] for item in entries}) >= 3]
        if len(items) > 12 and len(eligible) >= 2:
            remaining = len(items) - sum(len(group['items']) for group in eligible)
            identity = candidate_id([topic['id'], [[item['id'] for item in group['items']] for group in eligible]])
            proposals.append({'id': identity, 'kind': 'split', 'name': topic['name'], 'parent': topic['id'],
                              'groups': eligible, 'remaining': remaining, 'reason': 'Dois ou mais grupos com fontes e técnicas suficientes.'})
    return proposals

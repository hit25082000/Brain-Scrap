"""Scope policy shared by library reads and the Obsidian viewer."""
import json
import os
from pathlib import Path
import tempfile

from .speciality_privacy import ROOT
from .speciality_reference import digest, in_scope, inside, marker


POLICY_PATH = f'{ROOT}/Política de escopo.md'


def visible_revision(config, content):
    def visible(path):
        return isinstance(path, str) and in_scope(path, config['includes'], config['excludes'])

    items = [item for item in content['items'] if visible(item.get('path'))]
    filtered = {**content, 'items': items}
    if items != content['items']:
        for field in ('report', 'children', 'analysis', 'summary'):
            filtered.pop(field, None)
    if 'connections' in content:
        filtered['connections'] = [edge for edge in content['connections']
                                   if edge.get('sources') and all(map(visible, edge['sources']))]
    if 'issues' in content:
        filtered['issues'] = [issue for issue in content['issues'] if not issue.get('path') or visible(issue['path'])]
    return filtered


def write_policy(vault, key, config):
    path = inside(vault, POLICY_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    policy = {'cofre': digest(key), 'version': config['revision'],
              'includes': config['includes'], 'excludes': config['excludes']}
    if path.exists():
        previous = json.loads(path.read_text(encoding='utf-8').split('\n\n', 1)[1])
        if all(previous.get(field) == value for field, value in policy.items()):
            return
        if previous['cofre'] != policy['cofre'] or previous['version'] >= policy['version']:
            raise ValueError('Política tem outro publicador ou revisão mais recente.')
        policy['previous'] = previous['version']
    else:
        policy['previous'] = None
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.scope-', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write((marker('scope') + json.dumps(policy, ensure_ascii=False) + '\n').encode('utf-8'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)

"""Apply durable source decisions to a fresh set of grounded passages."""
from .speciality_recovery import passage, source_identity


def apply_corrections(items, sources, decisions):
    items = list(items)
    pending = []
    ids = {item['id'] for item in items}
    for decision in decisions:
        identity, path = decision['source_id'], decision['path']
        if decision['choice'] == 'exclude':
            items = [item for item in items if item['source_id'] != identity and item['path'] != path]
            ids = {item['id'] for item in items}
            continue
        matches = [source for source in sources.values()
                   if source_identity(source) == identity and source['revision'] == decision['revision']]
        found = next((source for source in matches if source['path'] == path),
                     matches[0] if len(matches) == 1 else None)
        if not found:
            pending.append(decision)
            continue
        for item in found['items']:
            if item['kind'] == 'Pista parcial':
                continue
            hit = passage(found, item)
            if hit['id'] not in ids:
                items.append(hit)
                ids.add(hit['id'])
            else:
                items = [hit if earlier['id'] == hit['id'] and earlier['source_id'] == identity else earlier
                         for earlier in items]
    return items, pending

"""Local passage retrieval with lexical and optional multilingual similarity."""
from pathlib import PurePosixPath
import re
import unicodedata

from .speciality_encoder import local_encoder
from .speciality_reference import digest, evidential, passage_id


STOP = frozenset(('a e o um uma os as da das do dos de com para por em ao aos na nas no nos '
                  'se que quando como antes depois isto isso esse esta essa este entre onde foi ser '
                  'mais menos cada outro outra também and the or an in for from with into by this that '
                  'must should can is are was be it to not no use usar confira confirme verifique').split())



def normalized(text):
    plain = unicodedata.normalize('NFKD', text.casefold())
    return ' '.join(re.findall(r'[^\W_]+', ''.join(char for char in plain if not unicodedata.combining(char))))


def tokens(text):
    return {word for word in normalized(text).split() if len(word) > 2 and word not in STOP and not word.isdecimal()}


def source_identity(source):
    return digest(source['url']) if source.get('url') else source['body_id']


def passage(source, item, *, score=0, group=None):
    return {**item, 'path': source['path'], 'revision': source['revision'],
            'source_id': source_identity(source), 'id': passage_id(item['quote']),
            'text': item['quote'], 'heading': group or item['section'] or 'Geral',
            'url': source.get('url'), 'score': score}


def linked_paths(sources, source):
    for target in source.get('links', []):
        resolved = target.removesuffix('.md').replace('\\', '/').casefold()
        hits = [path for path in sources if path.removesuffix('.md').casefold() == resolved]
        if not hits and '/' not in resolved:
            hits = [path for path in sources if PurePosixPath(path).stem.casefold() == resolved]
        if len(hits) == 1 and hits[0] != source['path']:
            yield hits[0]


def semantic_scores(encoder, offered, titles):
    queries = encoder.vectors(titles)
    passages = [item['quote'] for _, item, _ in offered]
    scores = (encoder.vectors(passages) @ queries.T).max(axis=1)
    # Use shorter phrases only where the paragraph also supplies context.
    eligible = sorted((i for i, score in enumerate(scores) if .16 <= score < .30),
                      key=lambda i: (-scores[i], i))[:24]
    phrases, owners = [], []
    for i in eligible:
        words = re.findall(r'[^\W_]+', passages[i])
        for start in range(min(len(words), 24)):
            phrase = ' '.join(words[start:start + 3])
            if len(tokens(phrase)) >= 2:
                phrases.append(phrase)
                owners.append(i)
    if phrases:
        phrase_scores = (encoder.vectors(phrases) @ queries.T).max(axis=1)
        for i, score in zip(owners, phrase_scores):
            scores[i] = max(scores[i], score)
    return scores


def recover(sources, title, terms=(), pinned=()):
    focus = tokens(' '.join([title, *terms]))
    offered = []
    for path, source in sorted(sources.items()):
        source_titles = [source['title'], *source.get('aliases', [])]
        title_match = normalized(title) in map(normalized, source_titles)
        for item in source['items']:
            if evidential(item):
                offered.append((source, item, title_match or path in pinned))
    if not offered:
        return []
    semantic = local_encoder()
    scores = []
    if semantic:
        queries = list(dict.fromkeys([title, *terms]))
        scores = semantic_scores(semantic, offered, queries)
    candidates = {}
    for i, (source, item, anchored) in enumerate(offered):
        matching = focus & tokens(item['quote'] + ' ' + item['section'])
        similarity = float(scores[i]) if len(scores) else 0.0
        if not anchored and (not focus or len(matching) < min(2, len(focus))) and similarity < 0.30:
            continue
        score = len(matching) * 3 + int(anchored) * 2 + round(similarity * 5, 4)
        hit = passage(source, item, score=score)
        current = candidates.get(hit['id'])
        if current is None or current['score'] < score:
            candidates[hit['id']] = hit
    return sorted(candidates.values(), key=lambda item: (-item['score'], item['path'], item['line']))

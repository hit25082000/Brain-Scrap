"""Find recurring subjects and distinct lines of evidence in a local corpus."""
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import PurePosixPath
import re

from .curation import STOP as COMMON_WORDS
from .speciality_encoder import local_encoder
from .speciality_recovery import normalized, tokens


GENERIC_TERMS = COMMON_WORDS | frozenset(
    'criar criado criada gerar mostrar explicar dar aprender fazer usar utilizar veja saiba clique link links '
    'canal pagina pessoal pessoa pessoas conteudos ferramenta ferramentas agora hoje dias todos todas muito '
    'muitos muitas ainda sempre assim aqui realmente coisa coisas quero queria vamos pode podem porque'.split()
)


def excerpt_label(text):
    clause = re.split(r'[,;.!?]', text, maxsplit=1)[0].strip()
    if len(clause) < 12:
        clause = text.rstrip('.')
    return clause if len(clause) <= 62 else clause[:62].rsplit(' ', 1)[0] + '…'


def short_label(text):
    words = re.findall(r'[^\W_]+', text)
    while len(words) > 3 and not tokens(words[0]):
        words.pop(0)
    return ' '.join(words[:3]).capitalize() or excerpt_label(text)


def subject_label(term, item):
    for word in re.findall(r'[^\W_]+', item['quote']):
        if normalized(word) == term:
            return word[0].upper() + word[1:]
    return term.capitalize()


def lexical_similarity(left, right):
    union = left | right
    return len(left & right) / len(union) if union else 0.0


def subtopics(group, items, words, get_similarity, lexical_weight):
    terms = set.intersection(*(words[i] for i in group))
    if len(group) < 4:
        return []
    if len({items[i]['section'].casefold() for i in group if items[i]['section']}) >= 2:
        return [(items[i], items[i]['section'] or excerpt_label(items[i]['quote'])) for i in group]

    def similarity(i, j):
        return get_similarity(i, j) + lexical_weight * lexical_similarity(words[i] - terms, words[j] - terms)

    # Optimize two disjoint pairs together. Selecting the strongest pair
    # first can leave two unrelated passages in the other subtopic.
    sample = group if len(group) <= 40 else [group[i * (len(group) - 1) // 39] for i in range(40)]
    pairs = sorted(((similarity(a, b), (a, b)) for a, b in combinations(sample, 2)
                    if items[a]['source_id'] != items[b]['source_id']), reverse=True)
    best, anchors = -1.0, None
    for score, pair in pairs:
        if score + pairs[0][0] <= best:
            break
        for other_score, other_pair in pairs:
            if not set(pair) & set(other_pair):
                if score + other_score > best:
                    best, anchors = score + other_score, (pair, other_pair)
                break
    if anchors is None:
        return []
    buckets = [list(pair) for pair in anchors]
    paired = set(anchors[0] + anchors[1])
    for i in group:
        if i not in paired:
            side = max(range(2), key=lambda side: sum(similarity(i, j) for j in anchors[side]) / 2)
            buckets[side].append(i)
    headings = [excerpt_label(items[indices[0]]['quote']) for indices in buckets]
    if headings[0] == headings[1]:
        return []
    return [(items[i], heading) for heading, indices in zip(headings, buckets) for i in indices]


def semantic_candidates(vectors, items):
    """Propose compact neighbourhoods, with bounded batches for pair scores."""
    n = len(items)
    emitted = set()
    np = local_encoder().np
    for offset in range(0, n, 48):
        scores = vectors[offset:offset + 48] @ vectors.T
        for row_index, row in enumerate(scores, offset):
            k = min(16, n)
            order = sorted(np.argpartition(row, -k)[-k:], key=lambda i: (-row[i], i))
            chosen = [row_index]
            sources = {items[row_index]['source_id']}
            for i in order:
                if items[i]['source_id'] in sources:
                    continue
                similarity = vectors[i] @ vectors[chosen].T
                if float(similarity.mean()) < 0.31 or float(similarity.min()) < 0.16:
                    continue
                chosen.append(i)
                sources.add(items[i]['source_id'])
                if len(chosen) < 4:
                    continue
                key = tuple(sorted(chosen))
                if key in emitted:
                    continue
                emitted.add(key)
                mat = vectors[chosen] @ vectors[chosen].T
                support = float((mat.sum() - len(chosen)) / (len(chosen) * (len(chosen) - 1)))
                if support < 0.33:
                    continue
                centroid = vectors[chosen].mean(axis=0)
                rankings = vectors @ centroid
                outsiders = [float(rankings[j]) for j in order if j not in chosen]
                margin = min(float(rankings[j]) for j in chosen) - max(outsiders, default=0.0)
                if margin >= -0.025:
                    yield support + margin, key


def cluster_passages(items):
    if len(items) < 4:
        return []
    # Link fragments, presentation words and generic verbs do not name a specialty.
    words = [tokens(re.sub(r'https?://\S+', ' ', item['quote'])) - GENERIC_TERMS for item in items]
    postings = defaultdict(list)
    for i, vocabulary in enumerate(words):
        for term in vocabulary:
            postings[term].append(i)
    local = local_encoder()
    vectors = local.vectors([item['quote'] for item in items]) if local else None
    weight = .2 if vectors is not None else 1.0

    def similarity(i, j):
        return float(vectors[i] @ vectors[j]) if vectors is not None else 0.0

    def distinct(group):
        unique = {}
        for i in group:
            unique.setdefault(items[i]['source_id'], i)
        return tuple(unique.values())

    def semantic_name(group):
        counts = Counter(word for i in group for word in words[i])
        repeated = {word: count for word, count in counts.items() if count > 1}
        if repeated:
            term = max(repeated, key=lambda word: (repeated[word] / len(postings[word]), repeated[word], word))
            return subject_label(term, next(items[i] for i in group if term in words[i]))
        medoid = max(group, key=lambda i: sum(similarity(i, j) for j in group))
        return short_label(items[medoid]['quote'])

    clusters = []
    covered = []
    if vectors is not None:
        contexts = defaultdict(list)
        for i, item in enumerate(items):
            if not item['section']:
                contexts[PurePosixPath(item['path']).parent].append(i)
        for group in contexts.values():
            group = distinct(group)
            if not 4 <= len(group) <= 24:
                continue
            # Directory proximity nominates passages. Content similarity
            # decides whether they form a group after outliers are removed.
            remaining = list(group)
            while len(remaining) >= 4:
                cohesion = [(sum(similarity(i, j) for j in remaining if j != i) / (len(remaining) - 1), i)
                            for i in remaining]
                weakest, outlier = min(cohesion)
                if weakest >= .23 and sum(value for value, _ in cohesion) / len(remaining) >= .28:
                    evidence = subtopics(remaining, items, words, similarity, weight)
                    if evidence:
                        covered.append(set(remaining))
                        clusters.append((semantic_name(remaining), evidence))
                    break
                remaining.remove(outlier)
    lexical = sorted(postings.items(), key=lambda pair: (-len(pair[1]), pair[0]))
    for term, occurrences in lexical:
        group = distinct(occurrences)
        if len(group) < 4 or any(len(set(group) & prior) >= .75 * len(group) for prior in covered):
            continue
        evidence = subtopics(group, items, words, similarity, weight)
        if evidence:
            covered.append(set(group))
            clusters.append((subject_label(term, items[group[0]]), evidence))
    if vectors is None:
        return clusters

    for _, group in sorted(semantic_candidates(vectors, items), key=lambda pair: (-pair[0], pair[1])):
        if any(len(set(group) & prior) >= .5 * min(len(group), len(prior)) for prior in covered):
            continue
        evidence = subtopics(group, items, words, similarity, weight)
        if evidence:
            clusters.append((semantic_name(group), evidence))
            covered.append(set(group))
    return clusters

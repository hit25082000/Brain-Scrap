"""Local curation of structured scraps. Only the original text supplies evidence."""
from collections import Counter
from dataclasses import dataclass
import hashlib
import html
import os
from pathlib import Path
import re
import unicodedata

import yaml

STOP = set("""com para uma que por dos das nas nos sobre como mais sem seu sua seus suas
essa esse isso esta este ser tem tambem entre muito quando pode voce vou vai aqui eles
ate sao esse nao mas dos fazer porque coisa assim tipo gente entao bem todo cada
the and for that you with they this what how all was are your from not have into can
out just like but about when one going really there them will thats now its our get
their these who has want dont some more right very know actually video post article
https www youtube fonte resumo conteudo original notas general parte guia""".split())
ALIASES = dict(ads='anuncios', advertising='anuncios', ad='anuncios', systems='sistemas',
               system='sistemas', code='codigo', agents='agentes', testing='testes',
               knowledge='conhecimento', creative='criativos', offers='ofertas',
               offer='ofertas', automation='automacao', sales='vendas')
RAW = re.compile(r'<pre(?: [^>]*)?>(.*?)</pre>\s*</details>', re.S)
NUMBERED = re.compile(r'\b(\d{1,2})\s+(?:dicas|passos|regras|formas|maneiras|tips|steps|rules)\b', re.I)
USER_NOTE_SECTION = re.compile(r'(?ms)^## (?:Nota pessoal|Minha nota)\s*\n.*?(?=^## |\Z)')


def fold(text):
    return ''.join(c for c in unicodedata.normalize('NFKD', text.casefold()) if not unicodedata.combining(c))


def words(text):
    for term in re.findall(r'[a-z0-9]+', fold(re.sub(r'https?://\S+', ' ', text))):
        if term not in STOP and not term.isdigit() and (len(term) >= 3 or term in ('ui', 'ux', 'ci', 'ia', 'ai', 'ad')):
            yield ALIASES.get(term, term)


def normalize_title(value):
    value = unicodedata.normalize('NFC', ' '.join(value.split()))
    value = re.sub(r'^(?:#+\s*|[-*>•]\s+)+', '', value)
    value = re.sub(r'\s+[-|–—]\s*(?:youtube|instagram|tiktok|x)$', '', value, flags=re.I)
    value = re.sub(r'[\[\]#^*\x60<>?"|\\/]+', ' ', value)
    value = re.sub(r'\s*[:_]+\s*', ' — ', value)
    value = ' '.join(value.strip(' .—').split())
    if len(value) > 100:
        value = value[:101].rsplit(' ', 1)[0][:100].rstrip(' .—')
    if value.isupper() and len(value) > 12:
        value = ' '.join(w if len(w) <= 3 else w.lower() for w in value.split())
    return value[:1].upper() + value[1:] or 'Sem título'


@dataclass
class Note:
    path: Path
    meta: dict
    body: str
    appendix: str
    raw: str

    def __post_init__(self):
        self.title = normalize_title(str(self.meta.get('title') or self.path.stem))
        self.tags = [str(t) for t in self.meta.get('tags') or []]
        self.focus = set(words(' '.join([self.title, *self.tags])))
        tokens = list(words(self.raw))
        self.terms = {t for t, _ in Counter(tokens).most_common(35)}
        self.shingles = set(zip(tokens, tokens[1:], tokens[2:], tokens[3:], tokens[4:]))
        self.digest = (hashlib.sha256(' '.join(self.raw.casefold().split()).encode()).hexdigest()
                       if self.raw.strip() else self.meta.get('source_hash'))

    @classmethod
    def parse(cls, path, text, raw=None):
        front, sep, content = text.lstrip('\ufeff').partition('\n---\n')
        if not sep or not front.startswith('---\n'):
            return
        meta = yaml.safe_load(front[4:])
        if not isinstance(meta, dict) or meta.get('brain_scrap') == 'thought' or not meta.get('source_type') or not meta.get('canonical_url'):
            return
        body, marker, appendix = content.partition('<details>')
        match = RAW.search(appendix)
        if raw is None:
            if not match and meta.get('brain_scrap') != 'curated':
                return
            raw = html.unescape(match[1]) if match else ''
        return cls(path, meta, body.strip(), marker + appendix, raw)


def catalog(root):
    """Exclude archives, hidden trees, junctions and unrelated personal notes."""
    for folder, dirs, files in os.walk(root):
        parent = Path(folder)
        dirs[:] = sorted(d for d in dirs if not d.startswith(('.', 'Instagram-'))
                         and d != 'Referências web' and (parent/d).resolve() == parent/d)
        for name in sorted(files):
            path = parent / name
            if not name.lower().endswith('.md') or path.is_symlink():
                continue
            try:
                with path.open(encoding='utf-8-sig') as stream:
                    if stream.readline(6).strip() != '---':
                        continue
                    note = Note.parse(path, '---\n' + stream.read())
            except (UnicodeError, yaml.YAMLError):
                continue
            if note:
                yield note


def rank(note, others):
    matches = []
    for other in others:
        if note.path == other.path or note.meta['canonical_url'] == other.meta['canonical_url']:
            continue
        shared = note.focus & other.focus
        common = (note.terms & other.terms) - shared
        anchors = (note.focus & other.terms) | (other.focus & note.terms)
        overlap = len(note.shingles & other.shingles) / max(len(note.shingles), 1)
        if note.digest and note.digest == other.digest:
            overlap = 1
        score = 4 * len(shared) + 2 * len(anchors - shared) + min(5, len(common))
        specific = (shared | anchors) - {'ia', 'ai', 'design', 'marketing', 'digital', 'software', '2026'}
        if overlap >= .8 or (score >= 8 and specific and (len(shared) >= 2 or len(specific) >= 3
                               or (shared & specific and len(common) >= 4))):
            matches.append((overlap, score, other))
    return sorted(matches, key=lambda m: (-int(m[0] >= .8), -m[0], -m[1], str(m[2].path)))


def coverage(title, body):
    expected = NUMBERED.search(title)
    if not expected:
        return ''
    total = int(expected[1])
    source_body = USER_NOTE_SECTION.sub('', body)
    lists = re.split(r'(?m)^## ', source_body)
    count = max(len(re.findall(r'(?m)^(?:\d+[.)]|[-*])\s+', part)) for part in lists)
    if count != total:
        return f'O título anuncia {total} itens. A maior lista tem {count}. Confira a fonte.'
    return ''


def evidence(note):
    summary = re.search(r'(?im)^## (?:summary|resumo)\s*\n([^\n]+)', note.body)
    key = set(words(summary[1])) if summary else set()
    candidates = []
    for m in re.finditer(r'.+?(?:[.!?]+(?=\s|$)|$)', note.raw, re.M):
        quote = m[0].strip()[:360]
        terms = set(words(quote))
        overlap = terms & (note.focus | key)
        if len(terms) >= 6 and len(overlap) >= 2 and not re.search(r'https?://', quote):
            score = len(overlap) + len(terms & note.focus) + min(len(terms), 20) / 20
            candidates.append((score, -m.start(), quote))
    return max(candidates)[2] if candidates else ''


def assess(note, matches, partial=False, passage=''):
    raw = note.raw.strip()
    sparse = (len(raw) < 100 or len(set(words(raw))) < 12 or fold(raw) == fold(note.title)
              or (len(raw) < 400 and 'https://t.co/' in raw))
    missing = coverage(note.title, note.body)
    if passage and passage not in note.raw:
        raise ValueError('O trecho não consta da fonte.')
    quote = '' if sparse else passage or evidence(note)
    warnings = []
    if sparse:
        warnings.append('Fonte insuficiente para sustentar uma síntese. Busque o material completo.')
    elif not quote:
        warnings.append('Não encontrei um trecho literal que sustente o tema. Revise a fonte.')
    if partial or '[!warning] Síntese parcial' in note.body:
        warnings.append('Leitura parcial. Confira o original antes de aplicar.')
    if missing:
        warnings.append(missing)
    level = 'Pista' if warnings else 'Relato'
    # The overlap score ignores numbers and common words such as "não".
    # It can suggest a comparison, but it cannot prove that the advice repeats.
    if matches and note.digest and note.digest == matches[0][2].digest:
        signal = 'Redundante'
        warnings.append(f'O texto da fonte se repete em “{matches[0][2].title}”.')
    elif matches and matches[0][0] >= .8:
        signal = 'Possível ruído'
        warnings.append(f'Compare com “{matches[0][2].title}”. Confira diferenças de valores, condições e negações.')
    elif warnings:
        signal = 'Possível ruído'
    else:
        signal = 'Sinal'
        warnings.append('Há um trecho da fonte sobre o tema e não foi detectada repetição substancial.')
    return level, signal, ' '.join(warnings), quote, sparse


def plain(text):
    return re.sub(r'([\\\[\]*_\x60])', r'\\\1', html.escape(' '.join(text.split()), quote=False))


def dump(meta, content):
    front = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False, default_flow_style=False)
    return f'---\n{front}---\n\n{content.strip()}\n'


def render(note, matches, category, links=True, partial=False, passage='', ambiguous=()):
    level, signal, reason, quote, sparse = assess(note, matches, partial, passage)
    note.meta.update(brain_scrap='curated', title=note.title, category=category,
                     confianca=level, sinal=signal, source_hash=note.digest)
    body = re.sub(r'(?ms)^## (?:Related Concepts|Conceitos relacionados)\s*\n.*?(?=^## |\Z)', '', note.body)
    body = re.sub(r'(?m)^# [^\n]*', lambda _: '# ' + note.title, body, count=1)
    if sparse:
        user_note_match = USER_NOTE_SECTION.search(body)
        user_note_block = user_note_match.group(0).rstrip() if user_note_match else ''
        body = re.split(r'(?m)^## ', body, maxsplit=1)[0].rstrip()
        if user_note_block:
            body += '\n\n' + user_note_block
        if not note.appendix and note.raw:
            body += '\n\n## Conteúdo original\n\n' + html.escape(note.raw)
    info = f'> [!info] {level} · {signal}\n> {plain(reason)}'
    if quote:
        info += '\n>\n> **Trecho da fonte**\n> ' + plain(quote)
    header, sep, rest = body.partition('\n## ')
    sections = [header.rstrip(), info]
    if sep:
        sections.append('## ' + rest.strip())
    if links:
        related = [n for _, _, n in matches if not re.search(r'[\[\]|#^]', n.path.stem)
                   and n.path.stem.casefold() not in ambiguous][:3]
        if related:
            sections.append('## Notas relacionadas\n\n' + '\n'.join(f'- [[{n.path.stem}]]' for n in related))
    if note.appendix:
        sections.append(note.appendix.rstrip())
    return dump(note.meta, '\n\n'.join(sections))


def destination(note, matches, others, root, proposed, settings):
    """Choose the closest established subject, then specialize on the tenth scrap."""
    if not settings.auto_organize_categories or settings.note_layout != 'flat':
        return proposed
    folder = proposed
    if matches:
        overlap, score, closest = matches[0]
        if overlap >= .8 or score >= 10:
            folder = closest.path.parent
    if folder == root:
        folder = proposed
    members = [n for n in others if n.path.parent == folder]
    if (len(members) < 9 or not settings.allow_new_categories
            or len(folder.relative_to(root).parts) >= settings.category_max_depth):
        return folder
    from .storage.obsidian import sanitize_category_segment
    base = set(words(folder.name))
    candidates = []
    for label in [*note.tags, *note.title.split()]:
        label = normalize_title(label.replace('-', ' '))
        terms = set(words(label)) - base - {'ia', 'ai'}
        if not terms or len(label) > 45:
            continue
        count = sum(terms <= n.focus for n in members)
        candidates.append((count, len(terms), -len(candidates), label))
    label = max(candidates)[3] if candidates else note.title[:40]
    niche = sanitize_category_segment(label)
    return folder / (niche if niche and niche != folder.name else 'Estudos de caso')

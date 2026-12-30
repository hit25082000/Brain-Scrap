"""Local evidence selection and append-only Obsidian publication."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import html
import html
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import quote
import yaml

from .curation import Note, RAW, words
from .speciality_privacy import MARKER, ROOT, generated, reserved_path
from .storage.obsidian import sanitize_title

ARCHIVE = 'Arquivo da curadoria'
SYNTHESES = 'Especialidades'
SYNTHESIS_TYPE = 'Síntese de especialidade'
MAX_NOTE = 1024 * 1024
PASSAGE_FORMAT = 2
MAX_PASSAGE = 600
HEADER = re.compile(r'^#{1,6}\s+(.+?)\s*#*\s*$')
ITEM = re.compile(r'^\s*(?:[-*+]\s+|\d+[.)]\s+|>\s*)')
PLAIN_HEADER = re.compile(r'^([\wÀ-ÿ][\wÀ-ÿ /-]{1,52}):$')
ACTION = re.compile(r'(?i)^(?:use|evite|faça|confira|pressione|compare|separe|limite|meça|teste|verifique|review|use|avoid|check|limit|measure|start|try|run|add|defina|aplique|registre|avalie|organize|reduza|comece|revise|mantenha|prefira|inclua|remova)\b')
INCIDENTAL = re.compile(
    r'(?i)\b(?:apenas|só|somente)\s+(?:uma?\s+)?(?:menção|citação)\b'
    r'|^\s*não\s+(?:há|existe[m]?|tratei|tratamos|aborda|discutimos|se aplica)\b'
    r'|^\s*(?:there (?:is|are) no|only mentioned)\b'
)


def evidential(item):
    return item['kind'] != 'Pista parcial' and not INCIDENTAL.search(item['quote'])


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode('utf-8')).hexdigest()


def passage_id(text):
    """Normalize layout only. Punctuation, quantities and negations change meaning."""
    return digest(' '.join(text.split()))


def inside(vault, relative, *, exists=False):
    path = vault / relative
    if not path.is_relative_to(vault) or path.resolve(strict=exists) != path:
        raise ValueError('Caminho fora do cofre ou redirecionado.')
    return path


def _excluded(relative, exclusions):
    parts = relative.parts
    return (reserved_path(relative) or any(part.startswith('.') for part in parts)
            or parts and parts[0].casefold() == ARCHIVE.casefold()
            or any(relative.as_posix().casefold() == value.casefold()
                   or relative.as_posix().casefold().startswith(value.casefold() + '/') for value in exclusions))


def in_scope(relative, includes, exclusions):
    relative = Path(relative)
    path = relative.as_posix().casefold()
    if relative.is_absolute() or ':' in path or '..' in relative.parts or not relative.parts:
        return False
    return not _excluded(relative, exclusions) and any(
        folder == '.' or path.startswith(folder.casefold().rstrip('/') + '/') for folder in includes
    )


def inventory(vault, includes, exclusions, previous=None, on_step=None, *, limit=None, deferred=None,
              prioritize=None):
    issues, sources = [], {}
    previous = previous or {}
    attempted = 0
    prioritized = 0
    seen = set()
    for entry in includes:
        try:
            base = inside(vault, Path(entry), exists=True)
            if not base.is_dir():
                raise ValueError
        except (ValueError, OSError):
            issues.append({'path': entry, 'reason': 'Pasta indisponível'})
            continue

        def error(exc):
            issues.append({'path': str(Path(exc.filename).relative_to(vault)), 'reason': 'Leitura indisponível'})

        for folder, dirs, files in os.walk(base, onerror=error):
            parent = Path(folder)
            dirs[:] = sorted(name for name in dirs if not _excluded((parent / name).relative_to(vault), exclusions)
                             and (parent / name).resolve() == parent / name)
            for filename in sorted(files):
                if on_step:
                    on_step(None, None)
                path = parent / filename
                relative = path.relative_to(vault)
                key = relative.as_posix()
                if key in seen or path.suffix.lower() != '.md' or _excluded(relative, exclusions):
                    continue
                seen.add(key)
                try:
                    inside(vault, relative, exists=True)
                    with path.open('rb') as stream:
                        raw = stream.read(MAX_NOTE + 1)
                    if len(raw) > MAX_NOTE:
                        raise ValueError('Nota acima do limite de leitura')
                    text = raw.decode('utf-8-sig')
                    if generated(relative, text):
                        continue
                    # An editorial synthesis is a reading of the sources, not another source.
                    if (relative.parts[0] == SYNTHESES and text.startswith('---')
                            and f'tipo_de_nota: {SYNTHESIS_TYPE}' in text.split('---', 2)[1].splitlines()):
                        continue
                    revision = digest(raw)
                    prior = previous.get(key)
                    if prior and prior['revision'] == revision and prior.get('passage_format') == PASSAGE_FORMAT:
                        sources[key] = prior
                    elif prioritize and prioritized < 25 and prioritize(key):
                        sources[key] = parse_source(key, text, revision)
                        prioritized += 1
                    elif limit is not None and attempted >= limit:
                        deferred.add(key)
                    else:
                        sources[key] = parse_source(key, text, revision)
                        attempted += 1
                        if on_step:
                            on_step(key, sources[key])
                except (OSError, ValueError, UnicodeError) as exc:
                    issues.append({'path': key, 'reason': 'Nota acima do limite de leitura'
                                   if str(exc) == 'Nota acima do limite de leitura' else 'Leitura indisponível'})
    return sources, issues


def excerpts(text):
    """Keep the entire passage, including a short final sentence and long transcripts."""
    text = text.strip()
    start = 0
    while len(text) - start > MAX_PASSAGE:
        window = text[start:start + MAX_PASSAGE + 1]
        ends = [m.start() for m in re.finditer(r'(?<=[.!?])\s+', window)]
        split = ends[-1] if ends else window.rfind(' ')
        if split <= 0:
            split = MAX_PASSAGE
        yield window[:split].rstrip()
        start += split
        while start < len(text) and text[start].isspace():
            start += 1
    if start < len(text):
        yield text[start:]


def _passage(quote, section, line, anchor='', partial=False):
    kind = 'Pista parcial' if partial else ('Técnica' if ACTION.match(quote) else 'Citação')
    return {'quote': quote, 'section': section, 'line': line, 'anchor': anchor, 'kind': kind}


def _original(text, partial):
    # The formatter places the first and last characters on the same lines as
    # the pre tags. Read the enclosed text before interpreting Markdown.
    block = RAW.search(text)
    if block is None:
        return []
    first = text.count('\n', 0, block.start(1)) + 1
    return [_passage(piece, 'Conteúdo original', line, partial=partial)
            for line, raw in enumerate(block[1].splitlines(), first)
            for piece in excerpts(html.unescape(raw))]


def _reading(lines, start, headings, partial):
    """Keep authored summaries and actions separate from verbatim source evidence."""
    sections = {'Resumo', 'Ideias principais', 'Ações práticas', 'Citações', 'Nota pessoal',
                'Minha nota', 'Testado por mim', 'Prévia', 'Conteúdo original'}
    selected, section = [], ''
    for index, line in enumerate(lines[start:], start + 1):
        stripped = line.strip()
        if stripped.startswith('<details'):
            break
        if heading := HEADER.match(line):
            section = heading[1].strip()
            continue
        if section not in sections or not stripped or stripped.startswith(('<', '[[', '![', '> [!')):
            continue
        anchor = section if headings[section] == 1 else ''
        selected.extend(_passage(quote, section, index, anchor, partial)
                        for quote in excerpts(ITEM.sub('', stripped)))
    return selected


def _markdown_passages(lines, start, headings, partial):
    section = ''
    fence = None
    for index, line in enumerate(lines[start:], start + 1):
        stripped = line.strip()
        if stripped.startswith(('```', '~~~')):
            marker = stripped[:3]
            fence = None if fence == marker else (fence or marker)
            continue
        if fence:
            continue
        if heading := HEADER.match(line):
            section = heading[1].strip()
            continue
        if heading := PLAIN_HEADER.fullmatch(stripped):
            section = heading[1]
            continue
        body = ITEM.sub('', stripped)
        if not body or body.startswith(('[[', '![', '<', 'http', '|', '[!')):
            continue
        for excerpt in excerpts(body):
            yield _passage(excerpt, section, index, section if headings[section] == 1 else '', partial)


def parse_source(path, text, revision):
    lines = text.splitlines()
    body_start = 0
    frontmatter = {}
    if lines and lines[0].strip() == '---':
        try:
            body_start = lines.index('---', 1) + 1
            frontmatter = yaml.safe_load('\n'.join(lines[1:body_start - 1])) or {}
        except (ValueError, yaml.YAMLError):
            raise ValueError('Frontmatter incompleto') from None
        if not isinstance(frontmatter, dict):
            raise ValueError('Frontmatter inválido')
    try:
        scrap = Note.parse(Path(path), text.replace('\r\n', '\n')) if body_start else None
    except Exception as exc:
        raise ValueError('Frontmatter inválido') from exc
    headings = Counter(match[1].strip() for line in lines if (match := HEADER.match(line)))
    partial = 'Síntese parcial' in text or bool(scrap and not scrap.raw)
    anchors = _original(text, partial) if scrap else list(_markdown_passages(lines, body_start, headings, partial))
    personal = bool(re.search(r'(?im)nota pessoal|minha nota|testado por mim|brain_scrap\s*:\s*thought|!\[', text))
    protected = bool(scrap or personal)
    title = next(iter(headings), Path(path).stem)
    tags = frontmatter.get('tags', [])
    if isinstance(tags, str):
        tags = tags.split(',')
    if not isinstance(tags, list):
        tags = []
    themes = [title, Path(path).parent.name]
    aliases = frontmatter.get('aliases', [])
    aliases = [aliases] if isinstance(aliases, str) else aliases
    aliases = [value for value in aliases if isinstance(value, str)] if isinstance(aliases, list) else []
    themes.extend(value.strip(' #').split('/')[0] for value in tags if isinstance(value, str))
    category = frontmatter.get('category', '')
    return {'path': path, 'revision': revision, 'title': title, 'items': anchors, 'protected': protected,
            'personal': personal, 'category': category.strip() if isinstance(category, str) else '',
            'signal': frontmatter.get('sinal'), 'partial': partial,
            'reading': _reading(lines, body_start, headings, partial) if scrap else [],
            'original_id': passage_id(scrap.raw) if scrap and scrap.raw.strip() else None,
            'passage_format': PASSAGE_FORMAT, 'aliases': aliases,
            'tags': [tag for tag in tags if isinstance(tag, str)],
            'links': [link.split('|', 1)[0].split('#', 1)[0] for link in re.findall(r'(?<!!)\[\[([^\]\n]+)\]\]', text)],
            'themes': sorted(set(name for name in themes if name and len(name) <= 100)),
            'url': scrap.meta.get('canonical_url') if scrap else None,
            'body_id': passage_id(text)}


def reference_items(sources, name, terms, pinned):
    focus = set(words(' '.join([name, *terms])))
    candidates = {}
    for path, source in sorted(sources.items()):
        context = set(words(path + ' ' + source['title']))
        for item in source['items']:
            if INCIDENTAL.search(item['quote']):
                continue
            concepts = set(words(item['quote'] + ' ' + item['section']))
            score = len(focus & context) * 2 + len(focus & concepts) * 3
            if path not in pinned and not score:
                continue
            identity = passage_id(item['quote'])
            hit = {**item, 'id': identity, 'text': item['quote'], 'path': path,
                   'revision': source['revision'], 'url': source['url'],
                   'heading': item['section'] or 'Geral', 'source_id': source['body_id'], 'score': score}
            if identity not in candidates or score > candidates[identity]['score']:
                candidates[identity] = hit
    return sorted(candidates.values(), key=lambda item: (-item['score'], item['path'], item['line']))


def marker(artifact):
    return f'---\nbrain_scrap: {MARKER}\nartifact_id: {artifact}\n---\n\n'


def markdown_literal(value):
    return re.sub(r'([\\`*_{}\[\]<>#!|])', r'\\\1', str(value)).replace('\n', ' ')


def _exclusive(vault, rel, data, *, allow_edit=False):
    path = inside(vault, rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        existing = path.read_bytes()
        if existing == data or (allow_edit and data.split(b'\n\n', 1)[0] == existing.split(b'\n\n', 1)[0]
                                and data.split(b'\n\n')[2].strip() in existing):
            return
        raise ValueError('Conflito em arquivo existente: ' + rel)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.speciality-', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def note_paths(topic):
    return (f'{ROOT}/{sanitize_title(topic["name"])}.md',
            f'{ROOT}/Conteúdo/{topic["id"]}.md')


def incorporation_intact(vault, topic):
    canonical, embed = note_paths(topic)
    try:
        note = inside(vault, canonical, exists=True).read_text(encoding='utf-8-sig')
        view = inside(vault, embed, exists=True).read_text(encoding='utf-8-sig')
    except (OSError, ValueError):
        return False
    fence = False
    for line in note.splitlines():
        if line.lstrip().startswith(('```', '~~~')):
            fence = not fence
        elif not fence and line.strip() == f'![[{embed[:-3]}]]':
            return view == marker(topic['id']) + f'```speciality-audition\n{topic["id"]}\n```\n'
    return False


def _literal_link(item):
    path = item['path']
    # Revision files live two levels below the vault root.
    href = '../../../' + quote(path, safe='/')
    if item['anchor']:
        href += '#' + quote(item['anchor'], safe='')
    return f'[Fonte, linha {item["line"]}]({href})'


def _markdown(topic, revision_id, content):
    data = json.dumps(content, ensure_ascii=False, separators=(',', ':')).replace('`', r'\u0060')
    lines = [marker(revision_id), '# ' + markdown_literal(topic["name"]), f'Revisão de {content["date"]}', '',
             '## Destaques']
    for item in content['items'][:12]:
        lines.append(f'- {markdown_literal(item["text"])} — {_literal_link(item)}' if 'path' in item else '- ' + markdown_literal(item['text']))
    groups = defaultdict(list)
    for item in content['items'][12:]:
        groups[item.get('heading', 'Geral')].append(item)
    for section, items in groups.items():
        lines.extend(['', '### ' + markdown_literal(section)])
        for item in items:
            lines.append(f'- {markdown_literal(item["text"])} — {_literal_link(item)}' if 'path' in item else '- ' + markdown_literal(item['text']))
    lines.extend(['', '```speciality-data', data, '```', ''])
    return '\n'.join(lines)


def read_latest(vault, topic_id):
    folder = inside(vault, f'{ROOT}/Revisões/{topic_id}')
    children = defaultdict(list)
    pending = False
    for path in sorted(folder.glob('*.commit.md')):
        try:
            meta = json.loads(path.read_text(encoding='utf-8').split('\n\n', 1)[1])
            expected = f'{ROOT}/Revisões/{topic_id}/{meta["id"]}.md'
            if meta['path'] != expected or meta['speciality'] != topic_id or meta['schema'] != 1:
                raise ValueError
            content = inside(vault, expected, exists=True).read_bytes()
            if digest(content) != meta['digest']:
                raise ValueError
            payload = content.decode('utf-8').rsplit('\n```speciality-data\n', 1)[1].split('\n```', 1)[0]
            meta['content'] = json.loads(payload)
            children[meta['previous']].append(meta)
        except (OSError, ValueError, KeyError, IndexError):
            pending = True
    current = None
    seen = set()
    while True:
        candidates = {item['id']: item for item in children.pop(current and current['id'], [])}
        if len(candidates) > 1:
            return {'state': 'conflict', 'revision': current}
        if not candidates:
            break
        current = next(iter(candidates.values()))
        if current['id'] in seen:
            return {'state': 'conflict', 'revision': None}
        seen.add(current['id'])
    written = {path.stem for path in folder.glob('*.md') if not path.name.endswith('.commit.md')}
    return {'state': 'pending' if pending or children or written - seen else 'ready', 'revision': current}


def prepare_generation(vault, topic, content):
    current = read_latest(vault, topic['id'])
    previous = current['revision']
    if current['state'] == 'conflict':
        raise ValueError('Conflito na referência.')
    if current['state'] == 'ready' and previous and all(previous['content'].get(key) == value for key, value in content.items()):
        return previous

    previous_id = previous and previous['id']
    date = datetime.now(timezone.utc).date().isoformat()
    if current['state'] == 'pending':
        folder = inside(vault, f'{ROOT}/Revisões/{topic["id"]}')
        incomplete = [path for path in folder.glob('*.md') if not path.name.endswith('.commit.md') and
                      not path.with_name(path.stem + '.commit.md').is_file()]
        if len(incomplete) == 1:
            try:
                parsed = json.loads(incomplete[0].read_text(encoding='utf-8').rsplit('\n```speciality-data\n', 1)[1].split('\n```', 1)[0])
                date = datetime.fromisoformat(parsed['date']).date().isoformat()
            except (OSError, IndexError, KeyError, ValueError):
                raise ValueError('Revisão incompleta ou incerta.') from None
    content = {**content, 'date': date}
    identity = digest(json.dumps([previous_id, content], ensure_ascii=False, sort_keys=True))[:32]
    rel = f'{ROOT}/Revisões/{topic["id"]}/{identity}.md'
    document = _markdown(topic, identity, content).encode('utf-8')
    return {'schema': 1, 'id': identity, 'speciality': topic['id'], 'previous': previous_id,
            'path': rel, 'digest': digest(document), 'content': content}


def publish(vault, topic, content, *, guard=None, prepared=None):
    if guard is not None:
        with guard():
            return _publish(vault, topic, prepared or prepare_generation(vault, topic, content))
    return _publish(vault, topic, prepared or prepare_generation(vault, topic, content))


def _publish(vault, topic, generation):
    canonical, embed = note_paths(topic)
    current = read_latest(vault, topic['id'])
    previous = current['revision']
    if previous and not incorporation_intact(vault, topic):
        raise ValueError('A nota canônica ou a incorporação foi alterada. Revise o conflito.')
    if current['state'] == 'conflict':
        raise ValueError('Conflito na referência.')
    if previous and previous == generation:
        return previous
    if generation['previous'] != (previous and previous['id']):
        raise ValueError('A geração anterior mudou. A publicação foi preservada.')
    identity = generation['id']
    rel = generation['path']
    document = _markdown(topic, identity, generation['content']).encode('utf-8')
    if digest(document) != generation['digest']:
        raise ValueError('Dados da geração divergentes.')
    if current['state'] == 'pending':
        folder = inside(vault, f'{ROOT}/Revisões/{topic["id"]}')
        valid = inside(vault, rel)
        if (not valid.is_file() or valid.read_bytes() != document or (folder / (identity + '.commit.md')).exists()):
            raise ValueError('Revisão incompleta ou incerta. Nenhum arquivo foi substituído.')
        if any(path.stem != identity and not path.name.endswith('.commit.md') and
               not path.with_name(path.stem + '.commit.md').is_file() for path in folder.glob('*.md')):
            raise ValueError('Mais de uma revisão incompleta. Revise as versões locais.')
    _exclusive(vault, canonical, (marker(topic['id']) + '# ' + markdown_literal(topic['name']) + '\n\n'
               + f'![[{embed[:-3]}]]\n\n## Anotações pessoais\n').encode(), allow_edit=True)
    _exclusive(vault, embed, (marker(topic['id']) + f'```speciality-audition\n{topic["id"]}\n```\n').encode())
    receipt = {key: value for key, value in generation.items() if key != 'content'}
    _exclusive(vault, rel, document)
    _exclusive(vault, rel[:-3] + '.commit.md', (marker(identity) + json.dumps(receipt) + '\n').encode())
    return generation

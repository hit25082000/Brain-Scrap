from abc import ABC, abstractmethod
import html
import re
import yaml
from ..models import NoteDraft, ScrapedSource


class NoteFormatter(ABC):
    @abstractmethod
    def format(self, source: ScrapedSource, existing_categories: list[str] | None = None) -> NoteDraft: ...


def _line(text):
    text = ' '.join(text.split()).strip()
    text = re.sub(r'^(?:(?:#{1,6}|[-+*>]|\d+[.)])\s+)+', '', text)
    if text.casefold().strip(' .-') in {'none', 'n/a', 'null', 'nenhum', 'nenhuma', 'não se aplica', ''}:
        return ''
    # The renderer owns headings, embeds and HTML, even for untrusted source material.
    return text.replace('<', '&lt;').replace('>', '&gt;').replace('![', r'\![')


def sanitize_user_note_markdown(text: str | None) -> str:
    if not isinstance(text, str):
        return ''
    normalized = text.replace('\r\n', '\n').replace('\r', '\n').strip()
    if not normalized:
        return ''
    lines = []
    for raw_line in normalized.split('\n'):
        line = raw_line.rstrip()
        if not line:
            lines.append('')
            continue
        line = re.sub(r'^#{1,2}\s+', '### ', line)
        line = line.replace('<', '&lt;').replace('>', '&gt;').replace('![', r'\![')
        lines.append(line)
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()


def render_obsidian_markdown(draft: NoteDraft, include_raw: bool = True, include_wikilinks: bool = True) -> str:
    title = _line(draft.title) or 'Sem título'
    tags = [re.sub(r'\s+', '-', t.strip().lstrip('#')).lower() for t in draft.tags]
    metadata = {'title': draft.title, 'category': draft.category, 'tags': list(dict.fromkeys(t for t in tags if t))}
    for key in ('url', 'canonical_url', 'source_type', 'author', 'published_at'):
        value = draft.source_metadata.get(key)
        if isinstance(value, (str, int, float, bool)):
            metadata[key] = value
    front = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False, default_flow_style=False).strip()
    sections = [f'---\n{front}\n---', '# ' + title]
    url = str(metadata.get('canonical_url') or metadata.get('url') or '')
    if url.startswith(('https://', 'http://')) and not re.search(r'[\s<>\[\]]', url):
        author = _line(str(metadata.get('author') or ''))
        sections.append('> [!info] Fonte' + (' · ' + author if author else '') + '\n> <' + url + '>')
    if draft.excerpted:
        sections.append('> [!warning] Síntese parcial\n> A fonte excedeu o limite de leitura. '
                        'A síntese considera trechos do início, do meio e do fim.')

    seen = {title.casefold()}
    headings = set()

    def unique(value):
        line = _line(value)
        identity = line.casefold().strip(' .')
        if not line or identity in seen:
            return ''
        seen.add(identity)
        return line

    def section(heading, body):
        if not body or not heading or heading.casefold() in headings:
            return
        headings.add(heading.casefold())
        sections.append('## ' + heading + '\n\n' + body)

    def bullets(items):
        return '\n'.join('- ' + line for item in items if (line := unique(item)))

    if draft.formatted_by == 'deterministic':
        sections.append('> [!info] Captura local\n> A formatação por IA não foi aplicada.')
        if user_note := sanitize_user_note_markdown(draft.user_note):
            section('Nota pessoal', user_note)
        # Keep one copy of the source, even when the collapsible appendix is disabled.
        if not include_raw:
            section('Conteúdo original', html.escape(draft.raw_content))
        elif len(draft.raw_content) > 500:
            section('Prévia', _line(draft.raw_content[:500].rsplit(' ', 1)[0]) + '…')
    else:
        if user_note := sanitize_user_note_markdown(draft.user_note):
            section('Nota pessoal', user_note)
        section('Resumo', unique(draft.summary))
        section('Ideias principais', bullets(draft.key_insights))
        reserved = {'nota pessoal', 'resumo', 'ações práticas', 'citações', 'conceitos relacionados'}
        for heading, points in draft.topics:
            name = _line(heading)
            if not name or name.casefold() in reserved or name.casefold() in headings or name.casefold() == title.casefold():
                name = 'Detalhes'
            section(name, bullets(points))
        if draft.detailed_notes_markdown.strip():
            # Legacy providers can return Markdown, but never own the document hierarchy.
            paragraphs = [unique(line) for line in draft.detailed_notes_markdown.splitlines()]
            section('Notas', '\n\n'.join(filter(None, paragraphs)))
        section('Ações práticas', bullets(draft.actionable_takeaways))
        original = ' '.join(draft.raw_content.split())
        quotes = []
        for item in draft.notable_quotes:
            quote = ' '.join(item.split()).strip('“”"‘’')
            if quote and quote in original and (line := unique(quote)):
                quotes.append('> ' + line)
        section('Citações', '\n\n'.join(quotes))
        concepts = [re.sub(r'[\[\]|\r\n#^<>]', '', c).strip() for c in draft.related_concepts]
        related = [f'[[{c}]]' if include_wikilinks else c for c in dict.fromkeys(concepts) if _line(c)]
        section('Conceitos relacionados', ' · '.join(related))

    if include_raw and draft.raw_content:
        sections.append('<details>\n<summary>Conteúdo original / transcrição</summary>\n\n'
                        '<pre style="white-space: pre-wrap; overflow-wrap: anywhere">'
                        + html.escape(draft.raw_content) + '</pre>\n</details>')
    return '\n\n'.join(sections) + '\n'

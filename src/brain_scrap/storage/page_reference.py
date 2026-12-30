"""Store a self-contained snapshot in the current vault, apart from F9 notes."""
from pathlib import Path
import html
import re
import tempfile
import unicodedata
from zipfile import ZipFile, ZIP_DEFLATED
from urllib.parse import quote, urlsplit
from uuid import UUID

from .obsidian import ObsidianVaultStorage, sanitize_title, WEB_REFERENCES as FOLDER, WEB_MARKER
from ..models import JobStatus, StorageReceipt
from ..scrapers.page_loader import PageError
from ..scrapers.website_downloader import WebsiteDownloader, full_markdown, _markdown_url

def _root(settings):
    vault = Path(settings.obsidian.vault_path).resolve(strict=True)
    domain = ObsidianVaultStorage(settings.obsidian)._target(vault)
    root = (domain / FOLDER).resolve()
    if not vault.is_dir() or root.parent != domain:
        raise PageError('Confira a pasta de referências do Obsidian.')
    return vault, root


def _label(value):
    return re.sub(r'[\[\]#|^<>\x60]', '', ' '.join(value.split())).strip()


def _note_body(markdown, title):
    """Nest the page under the note title, leaving source code and ZIP text alone."""
    lines = []
    in_code = False
    seen_heading = False
    for line in markdown.splitlines():
        if line.lstrip().startswith('\x60' * 3):
            in_code = not in_code
        heading = None if in_code else re.match(r'^(#{1,6}) (.+)$', line)
        if heading:
            duplicate = not seen_heading and _label(heading[2]).casefold() == title.casefold()
            seen_heading = True
            if duplicate:
                continue
            if len(heading[1]) < 6:
                line = '#' + line
        lines.append(line)
    return '\n'.join(lines).strip()


def _note(job, page, markdown):
    stamp = job.created_at.astimezone().isoformat(timespec='seconds')
    lines = [WEB_MARKER.rstrip(), f'mode: {job.page_mode}', f'captured: {stamp}', '---', '',
             f'# {job.title}', '', f'[Abrir página original]({_markdown_url(page.url)})']
    if job.page_mode != 'markdown':
        lines.extend(['', '## Referência de design', '', '[Baixar site estático](./site.zip)'])
        if page.design.get('colors'):
            lines.extend(['', '**Cores frequentes**  ' + ' · '.join(f'\x60{c}\x60' for c in page.design['colors'])])
        if page.design.get('fonts'):
            lines.extend(['', '**Famílias tipográficas**  ' + ' · '.join(_label(f) for f in page.design['fonts'])])
        if page.screenshot:
            lines.extend(['', '![Prévia da página](./previa.jpg)'])
    for warning in page.warnings:
        lines.extend(['', '> ' + warning])
    if markdown:
        body = _note_body(markdown, job.title)
        if body:
            lines.extend(['', '---', '', body])
    return '\n'.join(lines) + '\n'


def save_page(settings, job, page):
    job.title = _label(page.title)[:160] or urlsplit(page.url).hostname
    markdown = None
    if job.page_mode != 'design':
        try:
            markdown = full_markdown(page)
        except PageError:
            if job.page_mode == 'markdown':
                raise
            page.warnings.append('Sem texto legível para converter em Markdown. Confira a prévia.')
    def write(stage, filename):
        if job.page_mode != 'markdown':
            WebsiteDownloader(page).write_zip(stage / 'site.zip', markdown)
            if page.screenshot:
                (stage / 'previa.jpg').write_bytes(page.screenshot)
        (stage / filename).write_text(_note(job, page, markdown), encoding='utf-8')

    return _publish(settings, job, write)


def _plain_text(text):
    return re.sub(r'([\\\[\]*_~\x60])', r'\\\1', html.escape(text, quote=False))


def _quoted_text(text):
    return '\n'.join('> ' + line + '  ' for line in _plain_text(text).splitlines())


def save_x_archive(settings, job, archive):
    post = archive.source
    handle = archive.handle or 'i'
    stamp = job.created_at.astimezone().isoformat(timespec='seconds')
    first = post.text.strip().split('\n')[0]
    title = _label(unicodedata.normalize('NFKC', first))[:85] or archive.ident
    job.title = f'X - {handle} - {title}'
    lines = [WEB_MARKER.rstrip(), 'mode: x_archive', f'captured: {stamp}', '---', '',
             '# ' + _plain_text(job.title), '',
             f'[Abrir publicação no X](https://x.com/{handle}/status/{archive.ident}) · {stamp}', '',
             _quoted_text(post.text)]
    for name in archive.photos:
        number = name.split('-')[1].split('.')[0]
        lines.extend(['', f'![Foto {number}](./{name})'])
    for warning in archive.warnings:
        lines.extend(['', '> ' + warning])
    for heading, replies in [('Continuação do autor', archive.thread), ('Comentários selecionados', archive.comments)]:
        if not replies:
            continue
        lines.extend(['', '## ' + heading])
        if replies is archive.comments:
            lines.extend(['', 'Seleção automática por respostas do autor, perguntas, curtidas e extensão do texto.'])
        for reply in replies:
            author = ' · Autor' if reply.handle.casefold() == handle.casefold() else ''
            parent = f' · [Em resposta a](https://x.com/i/status/{reply.parent})' if reply.parent != archive.ident else ''
            lines.extend(['', f'[@{reply.handle}](https://x.com/{reply.handle}/status/{reply.id}){author}{parent}',
                          '', _quoted_text(reply.text)])
    if archive.available:
        lines.extend(['', f'Respostas únicas encontradas via Apify: {archive.available}. '
                      f'Incluídas na nota: {len(archive.thread) + len(archive.comments)}.'])

    def write(stage, filename):
        (stage / filename).write_text('\n'.join(lines) + '\n', encoding='utf-8')
        with ZipFile(stage / 'post.zip', 'w', compression=ZIP_DEFLATED) as package:
            package.write(stage / filename, 'post.md')
            for name, data in archive.photos.items():
                (stage / name).write_bytes(data)
                package.writestr(name, data)

    return _publish(settings, job, write)


def _publish(settings, job, write):
    vault, root = _root(settings)
    root.mkdir(parents=True, exist_ok=True)
    identifier = UUID(job.id).hex[:10]
    slug = sanitize_title(job.title[:60])
    target = root / f'{slug} - {identifier}'
    if target.exists() or target.is_symlink():
        raise PageError('Já existe uma referência com este identificador.')
    # Publish all siblings at once. Never clear an existing destination.
    with tempfile.TemporaryDirectory(prefix='.captura-', dir=root) as temp:
        stage = Path(temp)
        filename = f'{slug}.md'
        write(stage, filename)
        stage.rename(target)
    path = target / filename
    relative = path.relative_to(vault).with_suffix('').as_posix()
    link = f'obsidian://open?vault={quote(vault.name, safe="")}&file={quote(relative, safe="")}'
    return StorageReceipt(storage_id='obsidian', note_id=relative, path_or_uri=str(path),
                          deep_link=link if settings.obsidian.open_notification_link else None,
                          duplicate_action='created')


def page_file(settings, job, kind):
    if not (job and job.page_mode and job.status == JobStatus.completed and job.saved_path):
        return None
    try:
        _, root = _root(settings)
        note = Path(job.saved_path)
        parent = note.parent
        if (parent.resolve().parent != root or parent.resolve() != parent
                or not parent.name.endswith(' - ' + UUID(job.id).hex[:10])
                or note.suffix != '.md' or note.is_symlink() or not note.is_file()):
            return None
        if kind == 'markdown':
            return note
        if kind == 'zip' and job.page_mode in ('design', 'both', 'x_archive'):
            archive = parent / ('post.zip' if job.page_mode == 'x_archive' else 'site.zip')
            if archive.is_file() and not archive.is_symlink() and archive.resolve().parent == parent:
                return archive
    except (OSError, ValueError):
        pass
    return None

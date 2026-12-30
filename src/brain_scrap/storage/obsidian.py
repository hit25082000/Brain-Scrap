import hashlib
import json
import os
import re
import tempfile
import threading
import yaml
from collections import Counter
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from urllib.parse import quote
from .base import BrainStorage
from ..config import ObsidianSettings
from ..models import DuplicatePolicy, NoteDraft, StorageReceipt
from ..scrapers.base import canonicalize_url, instagram_post_code

WEB_REFERENCES = 'Referências web'
WEB_MARKER = '---\nbrain_scrap: page-archive\n'
INSTAGRAM_FOLDER = re.compile(r'Instagram-[A-Za-z0-9_-]{1,64}')


def _is_post_note(contents, code):
    # Only upgrade the source note, never a note that merely links to this post.
    front, sep, _ = contents.removeprefix('\ufeff').partition('\n---')
    if not sep or not front.startswith('---\n'):
        return False
    match = re.search(r'^(?:canonical_url|url): (https?://\S+)$', front, re.M)
    try:
        return bool(match and instagram_post_code(match[1]) == code)
    except ValueError:
        return False


def is_thought(path):
    """Identify product thoughts independently of their current vault folder."""
    try:
        with path.open(encoding='utf-8-sig') as stream:
            if stream.readline().strip() != '---':
                return False
            lines = []
            size = 0
            for line in stream:
                if line.strip() == '---':
                    break
                size += len(line)
                if size > 100000:
                    return False
                lines.append(line)
            meta = yaml.safe_load(''.join(lines))
            return isinstance(meta, dict) and meta.get('brain_scrap') == 'thought'
    except (OSError, UnicodeError, yaml.YAMLError):
        return False


def has_instagram_gallery(path, code):
    try:
        text = path.read_text(encoding='utf-8')
        marker = re.search(rf'<!-- brain-scrap:instagram {code} (\d{{1,2}}) -->', text)
        if not marker or not _is_post_note(text, code):
            return False
        count = int(marker[1])
        links = re.findall(rf'!\[[^\]\n]*\]\((Instagram-{code}/\d{{2}}\.(?:jpg|png|webp))\)', text)
        return (len(links) == count > 0 and
                all(Path(link).stem == f'{i:02d}' and (path.parent / link).is_file()
                    for i, link in enumerate(links, 1)))
    except (OSError, UnicodeError, ValueError):
        return False

_locks = {}
_locks_guard = threading.Lock()

def sanitize_title(title: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', title).strip(' .')[:150].rstrip(' .') or 'Untitled'
    if re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$)', value, re.I): value = '_' + value
    return value

def sanitize_category_segment(segment: str) -> str:
    # Remove traversal markers before applying the same Windows-safe rules as titles.
    cleaned = segment.replace('..', '').strip(' .')
    return sanitize_title(cleaned) if cleaned else ''

def _atomic_write(path, text):
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent, delete=False) as f:
            name = f.name
            f.write(text if isinstance(text, bytes) else text.replace('\n', os.linesep).encode('utf-8'))
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        if name and os.path.exists(name): os.unlink(name)

@contextmanager
def _vault_lock(vault):
    key = os.path.normcase(str(vault))
    with _locks_guard:
        lock = _locks.setdefault(key, threading.RLock())
    with lock:
        lock_path = vault / '.brain-scrap.lock'
        with lock_path.open('a+b') as f:
            if os.name == 'nt':
                import msvcrt
                f.seek(0, 2)
                if f.tell() == 0: f.write(b'0'); f.flush()
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX)
            try: yield
            finally:
                if os.name == 'nt':
                    f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else: fcntl.flock(f, fcntl.LOCK_UN)

class ObsidianVaultStorage(BrainStorage):
    storage_id = 'obsidian'
    display_name = 'Obsidian vault'
    def __init__(self, settings: ObsidianSettings): self.settings = settings
    def health_check(self): return {'ok': Path(self.settings.vault_path).is_dir()}
    def get_capabilities(self): return {'markdown': True, 'deep_link': True}
    def _target(self, vault):
        target = self.settings.target_folder
        win = PureWindowsPath(target)
        if not target or win.is_absolute() or win.drive or '..' in win.parts or '..' in Path(target).parts:
            raise ValueError('Target folder must be inside vault')
        folder = (vault / target).resolve()
        if not folder.is_relative_to(vault) or folder == vault: raise ValueError('Target folder must be inside vault')
        return folder

    def list_existing_categories(self):
        vault = Path(self.settings.vault_path).resolve(strict=True)
        root = self._target(vault)
        result = []
        thoughts = vault / 'thoughts'
        if root == thoughts or root.is_relative_to(thoughts):
            return result
        def scan(parent, depth):
            if depth >= self.settings.category_max_depth or not parent.is_dir(): return
            for child in parent.iterdir():
                if child.name.startswith('.') or child.is_symlink() or not child.is_dir(): continue
                if child == thoughts or INSTAGRAM_FOLDER.fullmatch(child.name): continue
                if parent == root and child.name == WEB_REFERENCES:
                    continue
                result.append(child.relative_to(root).as_posix())
                scan(child, depth + 1)
        scan(root, 0)
        return sorted(result)

    def attach_instagram_gallery(self, note_path, url, photos):
        code = instagram_post_code(url)
        vault = Path(self.settings.vault_path).resolve(strict=True)
        path = Path(note_path).resolve(strict=True)
        if not code or not path.is_relative_to(self._target(vault)) or path.suffix.lower() != '.md':
            raise ValueError('Invalid Instagram note path')
        with _vault_lock(vault):
            original = path.read_bytes()
            contents = original.decode('utf-8').replace('\r\n', '\n')
            if not _is_post_note(contents, code):
                raise ValueError('A nota existente pertence a outra publicação.')
            folder = path.parent / f'Instagram-{code}'
            if folder.resolve() != folder:
                raise ValueError('Invalid Instagram attachment folder')
            folder.mkdir(exist_ok=True)
            count = len(photos)
            marker = f'<!-- brain-scrap:instagram {code} {count} -->'
            lines = [marker, '## Carrossel do Instagram' if count > 1 else '## Imagem do Instagram']
            for i, (ext, data) in enumerate(photos, 1):
                if ext not in ('jpg', 'png', 'webp'):
                    raise ValueError('Invalid image extension')
                image = folder / f'{i:02d}.{ext}'
                if image.is_symlink() or (image.exists() and image.read_bytes() != data):
                    raise ValueError(f'Já existe outro arquivo no destino de {image.name}.')
                if not image.exists():
                    _atomic_write(image, data)
                lines.append(f'![Imagem {i} de {count}]({folder.name}/{image.name})')
            if f'<!-- brain-scrap:instagram {code} ' in contents:
                if not has_instagram_gallery(path, code):
                    raise ValueError('Confira os links das imagens na nota existente.')
                return
            if path.read_bytes() != original:
                raise ValueError('A nota foi alterada durante a captura. Tente novamente.')
            newline = '\r\n' if b'\r\n' in original else '\n'
            gallery = '\n\n'.join(lines) + '\n'
            prefix = '\n' if contents.endswith('\n') else '\n\n'
            _atomic_write(path, original + (prefix + gallery).replace('\n', newline).encode('utf-8'))

    def save_note(self, draft: NoteDraft, markdown: str, idempotency_key: str, *, curate=False,
                  links=True, partial=False, job=None, jobs=None) -> StorageReceipt:
        vault = Path(self.settings.vault_path).resolve(strict=True)
        if not vault.is_dir(): raise ValueError('Vault is not a directory')
        folder = self._target(vault)
        scan_root = folder
        if self.settings.auto_organize_categories:
            category = draft.category or self.settings.default_category
            parts = [sanitize_category_segment(part) for part in re.split(r'[/\\]+', category)]
            parts = [part for part in parts if part]
            if not parts: parts = ['General']
            folder = (folder.joinpath(*parts[:self.settings.category_max_depth])).resolve()
            if not folder.is_relative_to(vault) or folder == vault: raise ValueError('Target path escapes vault')
        title = sanitize_title(draft.title)
        with _vault_lock(vault):
            note = None
            if curate:
                from ..curation import Note, catalog, destination, rank, render
                note = Note.parse(None, markdown, draft.raw_content)
                if note:
                    others = list(catalog(scan_root))
                    matches = rank(note, others)
                    folder = destination(note, matches, others, scan_root, folder, self.settings)
                    if folder.resolve() != folder or not folder.is_relative_to(scan_root):
                        raise ValueError('Invalid curation folder')
                    title = sanitize_title(note.title)
                    category = folder.relative_to(scan_root).as_posix() if folder != scan_root else draft.category
                    names = Counter(p.stem.casefold() for p in vault.rglob('*.md') if p.is_file()) if links and matches else {}
                    ambiguous = {name for name, count in names.items() if count != 1}
                    markdown = render(note, matches, category, links, partial or draft.excerpted, ambiguous=ambiguous)
                    if names.get(title.casefold()):
                        suffix = 2
                        while names.get(f'{title} ({suffix})'.casefold()):
                            suffix += 1
                        title = f'{title} ({suffix})'
            parent = (folder / title if self.settings.note_layout == 'folder' else folder).resolve()
            if not parent.is_relative_to(vault): raise ValueError('Target path escapes vault')
            parent.mkdir(parents=True, exist_ok=True)
            index_path = vault / '.brain-scrap-index.json'
            if index_path.is_symlink(): raise ValueError('Invalid index path')
            index = json.loads(index_path.read_text(encoding='utf-8')) if index_path.exists() else {}
            url = draft.source_metadata.get('canonical_url') or draft.source_metadata.get('url')
            if url:
                try: url = canonicalize_url(str(url))
                except (ValueError, TypeError): url = str(url)
            keys = [hashlib.sha256(('key:' + idempotency_key).encode()).hexdigest()] if idempotency_key else []
            if url: keys.append(hashlib.sha256(('url:' + str(url)).encode()).hexdigest())
            path = None
            for key in keys:
                if key in index:
                    candidate = (vault / index[key]).resolve()
                    if not candidate.is_relative_to(vault): raise ValueError('Invalid indexed path')
                    if candidate.is_file() and candidate.is_relative_to(scan_root) and not is_thought(candidate): path = candidate; break
            if path is None and url:
                code = instagram_post_code(url) if 'instagram.com/p/' in url else None
                for candidate in scan_root.rglob('*.md'):
                    if candidate.is_symlink() or not candidate.is_file() or is_thought(candidate):
                        continue
                    try:
                        with candidate.open(encoding='utf-8') as stream:
                            prefix = stream.read(len(WEB_MARKER))
                            # F8 archives can contain hundreds of unrelated outbound links.
                            if prefix == WEB_MARKER:
                                continue
                            contents = prefix + stream.read()
                    except (OSError, UnicodeError):
                        continue
                    if code:
                        if _is_post_note(contents, code):
                            path = candidate.resolve()
                            break
                        continue
                    for found_url in re.findall(r'https?://[^\s<>\]\[\)\"\']+', contents):
                        try: same_url = canonicalize_url(found_url) == url
                        except (ValueError, TypeError): same_url = False
                        if same_url:
                            path = candidate.resolve()
                            break
                    if path is not None:
                        break
            action = 'skipped' if path else 'created'
            if path is None:
                path = parent / (title + '.md')
                if path.is_symlink(): raise ValueError('Invalid target path')
                if path.exists():
                    if not note and self.settings.duplicate_policy == DuplicatePolicy.skip: action = 'skipped'
                    elif note or self.settings.duplicate_policy == DuplicatePolicy.rename:
                        i = 2
                        while path.exists() or path.is_symlink():
                            path = parent / f'{title} ({i}).md'; i += 1
                        action = 'renamed'
                    else: action = 'overwritten'
                if action != 'skipped':
                    if job and markdown.startswith('---\n'):
                        markdown = '---\nbrain_scrap_capture_id: ' + str(job.id) + '\n' + markdown[4:]
                    _atomic_write(path, markdown)
            if job and note:
                if action == 'skipped':
                    note = Note.parse(path, path.read_text(encoding='utf-8-sig'))
                if note:
                    job.title, job.category = note.title, note.meta.get('category') or ''
                    job.confidence_label = note.meta.get('confianca', '')
                    job.signal_label = note.meta.get('sinal', '')
            for key in keys: index[key] = path.relative_to(vault).as_posix()
            if keys: _atomic_write(index_path, json.dumps(index, ensure_ascii=False))
            if (note and jobs and action != 'skipped' and self.settings.auto_organize_categories
                    and folder.parent != scan_root and sum(n.path.parent == folder.parent for n in others) >= 9):
                from .curated import specialize
                specialize(self.settings, jobs, scan_root, folder, matches)
            relative = path.relative_to(vault).with_suffix('').as_posix()
            link = f"obsidian://open?vault={quote(vault.name, safe='')}&file={quote(relative, safe='')}" if self.settings.open_notification_link else None
            return StorageReceipt(storage_id=self.storage_id, note_id=relative, path_or_uri=str(path), deep_link=link, duplicate_action=action)

from pathlib import Path
import secrets
from typing import Literal
from uuid import UUID

from .native_host import extension_origin
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

from ..speciality import SpecialityError
from ..speciality_recovery import normalized

PAGE_SIZE = 25
NO_DISCOVERY = ('A descoberta exige quatro fontes distintas, técnicas com evidência em pelo menos dois '
                'subtópicos e conteúdo que ainda não esteja coberto por uma especialidade.')


def suggestions_message(settings, cycle, total):
    if total:
        return ''
    if not settings['includes']:
        return 'Escolha as pastas do cofre antes de buscar sugestões.'
    if not cycle:
        return ('A rotina ainda não rodou.' if settings['enabled'] else
                'A revisão semanal está desativada e a rotina ainda não rodou. Você pode executar pelo painel.')
    if cycle['state'] == 'paused':
        return 'A rotina está pausada. Retome pelo painel para terminar a busca.'
    if cycle['state'] in ('queued', 'processing'):
        return 'A busca de especialidades está em andamento.'
    if cycle.get('config_revision', settings['revision']) != settings['revision']:
        return 'A rotina ainda não analisou a configuração atual. Execute pelo painel.'
    if cycle['state'] != 'ready' or cycle.get('remaining'):
        return 'A busca ainda tem pendências. Confira a revisão no painel.'
    return 'Busca concluída. Nenhuma sugestão nova está pendente. ' + NO_DISCOVERY


def extension_suggestion(proposal):
    split = proposal['kind'] == 'split'
    groups = proposal['groups'] if split else []
    examples = (item for group in groups for item in group['items'][:1]) if split else proposal['examples']
    return {
        'kind': proposal['kind'], 'name': proposal['name'], 'reason': proposal['reason'],
        'subtopics': [{'name': group['heading'], 'sources': group['sources']} for group in groups]
        if split else [{'name': heading} for heading in proposal['headings']],
        'sources': None if split else proposal['sources'],
        'evidence': [{'name': Path(item['path']).stem, 'line': item['line']} for item in examples],
    }


class LabelRule(BaseModel):
    category: str = Field(min_length=1, max_length=110)
    terms: list[str] = Field(min_length=1, max_length=30)

    @field_validator('category')
    @classmethod
    def category_name(cls, name):
        if not normalized(name):
            raise ValueError('Informe o nome da categoria.')
        return name.strip()

    @field_validator('terms')
    @classmethod
    def search_terms(cls, values):
        if any(not normalized(value) or len(value) > 100 for value in values):
            raise ValueError('Confira as palavras de cada regra.')
        return [value.strip() for value in values]


class ReviewRules(BaseModel):
    duplicates: bool = True
    empty: bool = True
    weak: bool = True
    labels: list[LabelRule] = Field(default_factory=list, max_length=50)


class Settings(BaseModel):
    enabled: bool = False
    includes: list[str] = Field(max_length=100)
    excludes: list[str] = Field(default_factory=list, max_length=100)
    revision: int = Field(ge=0)
    inspect_links: bool = False
    frequency: Literal['weekly', 'daily'] = 'weekly'
    weekday: int = Field(default=0, ge=0, le=6)
    review_time: str = Field(default='09:00', pattern=r'^(?:[01]\d|2[0-3]):[0-5]\d$')
    rules: ReviewRules = Field(default_factory=ReviewRules)


class Organization(BaseModel):
    action: Literal['preview', 'apply', 'undo']
    mode: Literal['topic', 'folder', 'category'] = 'topic'
    fingerprint: str = Field(default='', max_length=64)


class Review(BaseModel):
    action: Literal['keep', 'remove', 'restore']
    targets: list[str] = Field(min_length=1, max_length=100)
    fingerprint: str = Field(min_length=1, max_length=64)


class Decision(BaseModel):
    id: UUID
    action: Literal['create', 'correct', 'suggest', 'accept', 'dismiss', 'keep', 'prepare', 'verify', 'restore', 'verify_restore',
                    'preview_batch', 'authorize_batch', 'preview_discovery', 'authorize_discovery']
    target: str | None = Field(default=None, max_length=72)
    name: str = Field(default='', max_length=110)
    purpose: str = Field(default='', max_length=300)
    terms: list[str] = Field(default_factory=list, max_length=30)
    sources: list[str] = Field(default_factory=list, max_length=30)
    model: Literal['gpt-6-luna', 'gpt-6.1-terra'] = 'gpt-6.1-terra'
    fingerprint: str = Field(default='', max_length=64)
    source: str = Field(default='', max_length=1000)
    source_revision: str = Field(default='', max_length=64)
    choice: Literal['include', 'exclude', 'auto'] = 'auto'


class Run(BaseModel):
    id: UUID
    action: Literal['discover', 'run', 'resume', 'stop'] = 'run'
    target: str | None = Field(default=None, max_length=64)


def speciality_router(service):
    router = APIRouter()
    token = secrets.token_urlsafe(32)

    def is_loopback(request):
        return (request.client and request.client.host in ('127.0.0.1', '::1', 'localhost')
                and request.url.hostname in ('127.0.0.1', 'localhost'))

    def local(request: Request):
        from fastapi import HTTPException

        origin = request.headers.get('origin')
        if (not is_loopback(request)
                or origin is not None and origin != str(request.base_url).rstrip('/')
                or request.headers.get('sec-fetch-site') == 'cross-site'
                or (request.method != 'GET' and request.headers.get('x-speciality-session') != token)):
            raise HTTPException(403, detail={'code': 'forbidden', 'message': 'Abra o painel local.'})

    def extension_only(request: Request):
        from fastapi import HTTPException

        if not is_loopback(request) or not extension_origin() or request.headers.get('origin') != extension_origin():
            raise HTTPException(403, detail='Abra a extensão Brain-Scrap.')

    def local_page(request: Request):
        # The popup may open the static shell in a top-level tab. Reads and
        # writes still go through the separate same-origin API guards.
        headers = request.headers
        if (is_loopback(request) and headers.get('sec-fetch-mode') == 'navigate'
                and headers.get('sec-fetch-dest') == 'document'
                and headers.get('origin') in (None, extension_origin())):
            return
        local(request)

    def respond(action, *, status=200):
        try:
            value = action()
            return JSONResponse(value, status_code=status(value) if callable(status) else status,
                                headers={'Cache-Control': 'no-store'})
        except (SpecialityError, ValueError, OSError) as exc:
            code = getattr(exc, 'code', 'stale_revision' if isinstance(exc, ValueError) else 'vault_unavailable')
            statuses = {'invalid_request': 422, 'vault_unavailable': 503, 'stale_revision': 409,
                        'run_active': 409, 'not_found': 404}
            return JSONResponse({'code': code, 'message': str(exc) if not isinstance(exc, OSError)
                                 else 'Não foi possível acessar o cofre.'}, status_code=statuses[code])

    @router.get('/speciality-audition', dependencies=[Depends(local_page)])
    def page():
        return FileResponse(Path(__file__).parent / 'static' / 'speciality-audition.html',
                            headers={'Cache-Control': 'no-store', 'Content-Security-Policy':
                                     "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"})

    @router.get('/api/speciality-audition', dependencies=[Depends(local)])
    def status(request: Request, cursor: int = Query(default=0, ge=0, le=1000000), summaries: bool = False):
        from fastapi import HTTPException

        if request.headers.get('sec-fetch-site') not in (None, 'same-origin'):
            raise HTTPException(403, detail='Abra o painel local.')

        def handle():
            data = service.status(include_topics=not summaries)
            count = max(len(data['proposals']), len(data['moves']))
            start = min(cursor, max(0, ((count - 1) // PAGE_SIZE) * PAGE_SIZE))
            total = sum(p['kind'] in ('topic', 'split') for p in data['proposals'])
            return {**data, 'session': token, 'cursor': start, 'review_total': count,
                    'suggestion_total': total,
                    'suggestion_message': suggestions_message(data['settings'], data['cycle'], total),
                    'proposals': data['proposals'][start:start + PAGE_SIZE], 'moves': data['moves'][start:start + PAGE_SIZE]}
        return respond(handle)

    @router.get('/api/speciality-audition/library', dependencies=[Depends(local)])
    def library(query: str = Query(default='', max_length=110), cursor: str = Query(default='', max_length=32)):
        return respond(lambda: {**service.library(query, cursor, PAGE_SIZE), 'session': token})

    @router.get('/api/speciality-audition/library/{identity}', dependencies=[Depends(local)])
    def book(identity: str, offset: int = Query(default=0, ge=0, le=1000000)):
        return respond(lambda: service.library_detail(identity, offset))

    @router.get('/api/speciality-audition/library/{identity}/sources', dependencies=[Depends(local)])
    def book_sources(identity: str, query: str = Query(default='', max_length=150)):
        return respond(lambda: service.library_sources(identity, query))

    @router.get('/api/speciality-audition/source', dependencies=[Depends(local)])
    def source(path: str = Query(max_length=1000), revision: str = Query(max_length=64)):
        return respond(lambda: service.reading_source(path, revision))

    @router.post('/api/speciality-audition/organization', dependencies=[Depends(local)])
    def organize(body: Organization):
        return respond(lambda: service.organize(body.action, body.mode, body.fingerprint))

    @router.get('/api/speciality-audition/review', dependencies=[Depends(local)])
    def review(status: Literal['pending', 'removed', 'kept'] = 'pending', offset: int = Query(default=0, ge=0)):
        return respond(lambda: service.review_queue(status, offset))

    @router.post('/api/speciality-audition/review', dependencies=[Depends(local)])
    def decide_review(body: Review):
        return respond(lambda: service.review_decision(body.action, list(dict.fromkeys(body.targets)), body.fingerprint))

    # POST gives Chromium a browser-controlled Origin. This route only reads the review queue.
    @router.post('/api/speciality-audition/extension', dependencies=[Depends(extension_only)])
    def extension_status(cursor: int = Query(default=0, ge=0, le=1000000)):
        def handle():
            try:
                vault, key = service.vault()
            except SpecialityError as exc:
                if exc.code != 'vault_unavailable':
                    raise
                return {'suggestions': [], 'next_cursor': None,
                        'message': 'Configure um cofre local no Brain-Scrap para buscar sugestões.'}
            config = service.config(key)
            proposals = [p for p in service.review_proposals(key, config) if p['kind'] in ('topic', 'split')]
            end = cursor + PAGE_SIZE
            data = {'suggestions': [extension_suggestion(p) for p in proposals[cursor:end]],
                    'next_cursor': end if end < len(proposals) else None,
                    'fixture': service.fixture(vault),
                    'message': suggestions_message(config, service.cycle(key), len(proposals))}
            if not data['fixture']:
                state = service.library_state(key)
                data['library'] = {'categories': len(state['books']), 'pending': len(state['pending']),
                                   'removed': state['totals'].get('removed', 0)}
            return data
        return respond(handle)

    @router.put('/api/speciality-audition/settings', dependencies=[Depends(local)])
    def settings(body: Settings):
        return respond(lambda: service.save_config(service.vault()[1], body.model_dump()))

    @router.post('/api/speciality-audition/decisions', dependencies=[Depends(local)])
    def decision(body: Decision):
        def handle():
            if body.action == 'create':
                return service.create_by_title(body.id.hex, body.name)
            if body.action == 'correct' and body.target:
                return service.correct_source(body.id.hex, body.target, body.source, body.source_revision,
                                              body.choice, body.fingerprint)
            if body.action == 'preview_discovery':
                return service.preview_discovery(body.id.hex)
            if body.action == 'authorize_discovery':
                return service.authorize_discovery(body.id.hex, body.fingerprint)
            if body.target:
                if body.action == 'preview_batch':
                    return service.semantic_batch(body.target, body.model)[0]
                if body.action == 'authorize_batch':
                    return service.authorize_semantic(body.id.hex, body.target, body.model, body.fingerprint)
                if body.action == 'suggest':
                    raise SpecialityError('invalid_request', 'A decisão existente exige aceite ou dispensa.')
                if body.action not in ('accept', 'dismiss'):
                    return service.cleanup_decision(body.target, body.action)
                return service.decide_proposal(body.target, body.action, request_id=body.id.hex,
                                               fingerprint=body.fingerprint)
            if body.action not in ('suggest', 'accept'):
                raise SpecialityError('invalid_request', 'Escolha uma proposta.')
            return service.draft_decision(body.id.hex, body.action, body.name, body.purpose,
                                          body.terms, body.sources)
        if body.action == 'create':
            return respond(handle, status=lambda result: 200 if result.pop('repeated', False) else 201)
        return respond(handle, status=201 if body.action == 'suggest' else 200)

    @router.post('/api/speciality-audition/runs', dependencies=[Depends(local)])
    def run(body: Run):
        return respond(lambda: service.request_run(body.id.hex, body.action, target=body.target),
                       status=lambda result: 200 if result.pop('repeated', False) else 202)

    return router

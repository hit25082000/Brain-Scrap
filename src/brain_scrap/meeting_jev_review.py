"""Review UI and one-time consent for prepared meeting evidence.

The extension submits a user-selected crop. The review page displays the exact
image and requires confirmation before it can be sent to TypeSafe.
"""
import base64
import binascii
import hashlib
import html
import io
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass

from .desktop.native_host import extension_origin
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from PIL import Image

from .meeting_jev import ImageApproval, _validate_image, suggest_speaker
from .config import data_dir


@dataclass
class _Pending:
    session_id: str
    images: tuple[bytes, ...]
    candidates: tuple[str, ...]
    expires: float
    timestamp: float = 0
    viewed: bool = False


class MeetingJevReviews:
    def __init__(self, key_provider=None, *, decision=suggest_speaker):
        self.key_provider = key_provider or (lambda: os.environ.get("BRAIN_SCRAP_COMMUNITY_" + 'TYPESAFE_API_KEY', ''))
        self.decision = decision
        self.pending = {}
        self.lock = threading.Lock()

    def register(self, session_id: str, images: list[bytes], candidates: list[str], timestamp: float = 0) -> str:
        """Register already masked evidence and return a one-use review URL.

        The caller provides the crop and candidate names for the session.
        """
        if not session_id or not 1 <= len(images) <= 4 or not 1 <= len(candidates) <= 254:
            raise ValueError('Invalid review')
        if len(set(candidates)) != len(candidates) or any(
            not isinstance(c, str) or not c.strip() or len(c) > 200 for c in candidates
        ):
            raise ValueError('Invalid candidates')
        if sum(len(image) for image in images) > 24 * 1024 * 1024:
            raise ValueError('Images exceed limit')
        for image in images:
            _validate_image(image)
        token = secrets.token_urlsafe(32)
        with self.lock:
            now = time.monotonic()
            self.pending = {key: value for key, value in self.pending.items() if value.expires > now}
            self.pending[token] = _Pending(session_id, tuple(images), tuple(candidates), now + 900, timestamp)
        return '/api/meeting-jev/review/' + token

    def _get(self, token):
        item = self.pending.get(token)
        if item is None or item.expires <= time.monotonic():
            self.pending.pop(token, None)
            raise HTTPException(404, 'Review expired or unavailable')
        return item

    def router(self):
        router = APIRouter()

        class Evidence(BaseModel):
            session_id: str
            image_base64: str
            candidates: list[str]
            timestamp: float

        @router.post('/api/meeting-jev/evidence')
        async def prepare_evidence(body: Evidence, request: Request):
            if not extension_origin() or request.headers.get('origin') != extension_origin():
                raise HTTPException(403, 'Invalid extension origin')
            try:
                session_id = str(uuid.UUID(body.session_id))
            except ValueError as exc:
                raise HTTPException(400, 'Invalid meeting id') from exc
            if not (data_dir() / 'meetings' / session_id / 'meeting.json').is_file():
                raise HTTPException(404, 'Meeting not found')
            if not 0 <= body.timestamp <= 86400 or len(body.image_base64) > 16 * 1024 * 1024:
                raise HTTPException(400, 'Invalid evidence')
            try:
                image = base64.b64decode(body.image_base64, validate=True)
                # Padding preserves the crop and meets the provider's minimum size.
                with Image.open(io.BytesIO(image)) as source:
                    if source.format not in ('PNG', 'JPEG') or getattr(source, 'n_frames', 1) != 1:
                        raise ValueError('Invalid image format')
                    width, height = source.size
                    if width > 1568 or height > 1568 or width < 1 or height < 1:
                        raise ValueError('Invalid image dimensions')
                    if width < 280 or height < 280:
                        padded = Image.new('RGB', (max(280, width), max(280, height)), 'white')
                        padded.paste(source.convert('RGB'), (0, 0))
                        output = io.BytesIO()
                        padded.save(output, format='PNG')
                        image = output.getvalue()
                url = self.register(session_id, [image], body.candidates, body.timestamp)
            except (ValueError, binascii.Error, OSError) as exc:
                raise HTTPException(400, 'Invalid evidence') from exc
            return {'review_url': url}

        @router.get('/api/meeting-jev/review/{token}', response_class=HTMLResponse)
        def preview(token: str):
            with self.lock:
                item = self._get(token)
                item.viewed = True
                images = tuple(item.images)
                candidates = tuple(item.candidates)
                timestamp = item.timestamp
            pictures = ''.join(
                '<img alt="Recorte da reunião" src="data:' + _validate_image(image) +
                ';base64,' + base64.b64encode(image).decode('ascii') + '">'
                for image in images
            )
            names = ''.join('<li>' + html.escape(name) + '</li>' for name in candidates)
            page = f"""<!doctype html><html lang="pt-BR"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Revisar consulta ao JEV</title>
<style>body{{font:16px system-ui;max-width:720px;margin:2rem auto;padding:0 1rem}}
img{{display:block;max-width:100%;max-height:480px;margin:1rem 0}}
button{{padding:.7rem 1rem;margin-right:.5rem}} #result{{white-space:pre-wrap}}</style>
<h1>Consultar o JEV</h1><p>Os recortes abaixo e a lista de candidatos serão enviados à TypeSafe.</p>
<p>Instante da reunião: {timestamp:.1f} s.</p>
{pictures}<h2>Candidatos</h2><ul>{names}</ul>
<button id="send">Confirmar envio</button><button id="cancel">Cancelar</button>
<p id="result" role="status"></p>
<script>
const result = document.getElementById('result');
document.getElementById('send').onclick = async () => {{
  document.getElementById('send').disabled = true;
  try {{
    const response = await fetch(location.pathname + '/confirm', {{
      method: 'POST', headers: {{'Content-Type':'application/json'}}, body: JSON.stringify({{confirmed:true}})
    }});
    const data = await response.json();
    result.textContent = response.ok ? (data.candidate ? 'Sugestão: ' + data.candidate + '. Confirme na revisão da transcrição.' : 'Resultado inconclusivo. Revise manualmente.') : 'A consulta não pôde ser realizada. Revise manualmente.';
  }} catch {{ result.textContent = 'A consulta não pôde ser realizada. Revise manualmente.'; }}
}};
document.getElementById('cancel').onclick = () => {{ document.getElementById('send').disabled = true; result.textContent = 'Consulta cancelada.'; }};
</script></html>"""
            return HTMLResponse(page, headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                'Content-Security-Policy': "default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"})

        class Confirmation(BaseModel):
            confirmed: bool

        @router.post('/api/meeting-jev/review/{token}/confirm')
        async def confirm(token: str, body: Confirmation, request: Request):
            origin = request.headers.get('origin', '').rstrip('/')
            if origin != str(request.base_url).rstrip('/'):
                raise HTTPException(403, 'Invalid origin')
            if body.confirmed is not True:
                raise HTTPException(400, 'Confirmation required')
            with self.lock:
                item = self._get(token)
                if not item.viewed:
                    raise HTTPException(403, 'Preview required')
                del self.pending[token]
            hashes = tuple(hashlib.sha256(image).hexdigest() for image in item.images)
            result = await run_in_threadpool(self.decision, item.session_id, list(item.images),
                list(item.candidates), ImageApproval(item.session_id, hashes), self.key_provider())
            return {'candidate': result.candidate, 'reason': result.reason, 'session_id': item.session_id,
                    'timestamp': item.timestamp}

        return router

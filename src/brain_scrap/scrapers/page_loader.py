"""Render a single public URL in a fresh browser, with bounded, pinned GETs."""
import asyncio
from dataclasses import dataclass, field
from ipaddress import ip_address
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from playwright.async_api import async_playwright, Error as BrowserError

from .base import URLClassifier

MAX_REQUESTS = 320
MAX_TOTAL = 96 * 1024 * 1024
MAX_RESOURCE = 12 * 1024 * 1024
MAX_HEIGHT = 30000


class PageError(ValueError):
    pass


@dataclass
class Resource:
    url: str
    body: bytes
    content_type: str
    kind: str
    headers: dict = field(default_factory=dict)


@dataclass
class RenderedPage:
    url: str
    title: str
    html: str
    base: str
    resources: dict[str, Resource] = field(default_factory=dict)
    screenshot: bytes | None = None
    design: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


class PublicFetcher:
    """Do not delegate DNS, credentials, redirects or ambient proxies to the browser."""
    def __init__(self, client):
        self.client = client
        self.count = self.size = self.missing = 0
        self.addresses = {}
        self.gate = asyncio.Semaphore(12)

    async def pin(self, url):
        URLClassifier.validate(url)
        parts = urlsplit(url)
        host = parts.hostname.encode('idna').decode('ascii')
        port = parts.port or (443 if parts.scheme == 'https' else 80)
        if port not in (80, 443):
            raise ValueError('Use uma página pública nas portas HTTP ou HTTPS padrão.')
        if host not in self.addresses:
            records = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addresses = [ip_address(record[4][0]) for record in records]
            if not addresses or any(not addr.is_global or addr.is_multicast for addr in addresses):
                raise ValueError('Endereço não público.')
            self.addresses[host] = min(addresses, key=lambda a: a.version)
        addr = self.addresses[host]
        netloc = f'[{addr}]' if addr.version == 6 else str(addr)
        pinned = urlunsplit((parts.scheme, f'{netloc}:{port}', parts.path, parts.query, ''))
        return pinned, host

    async def get(self, url, kind, headers):
        async with self.gate, asyncio.timeout(18):
            for _ in range(6):
                self.count += 1
                if self.count > MAX_REQUESTS or self.size >= MAX_TOTAL:
                    raise ValueError('Limite de recursos atingido.')
                pinned, host = await self.pin(url)
                # An explicit Request keeps the client cookie jar out of subsequent requests.
                outbound = {k: v for k, v in headers.items() if k in ('accept', 'accept-language', 'user-agent', 'origin')}
                outbound['host'] = httpx.URL(url).netloc.decode('ascii')
                outbound['accept-encoding'] = 'identity'
                req = httpx.Request('GET', pinned, headers=outbound, extensions={'sni_hostname': host})
                response = await self.client.send(req, stream=True, follow_redirects=False)
                try:
                    if response.is_redirect and 'location' in response.headers:
                        url = urljoin(url, response.headers['location'])
                        continue
                    response.raise_for_status()
                    content_type = response.headers.get('content-type', '')
                    if kind == 'document' and content_type.split(';')[0].lower().strip() not in ('text/html', 'application/xhtml+xml'):
                        raise PageError('O link não retornou uma página HTML.')
                    if int(response.headers.get('content-length', 0)) > MAX_RESOURCE:
                        raise ValueError('Recurso grande demais.')
                    data = bytearray()
                    async for chunk in response.aiter_bytes(65536):
                        self.size += len(chunk)
                        if len(data) + len(chunk) > MAX_RESOURCE or self.size > MAX_TOTAL:
                            raise ValueError('Limite de download atingido.')
                        data.extend(chunk)
                    allowed = ('content-type', 'access-control-allow-origin', 'cross-origin-resource-policy',
                               'content-security-policy', 'x-content-type-options')
                    return Resource(url, bytes(data), content_type, kind,
                                    {k: v for k, v in response.headers.items() if k in allowed})
                finally:
                    await response.aclose()
        raise ValueError('Redirecionamentos demais.')


# Adapted from Design System / Site Desktop / Website-Downloader. Scroll in
# viewport increments for lazy loading. Bound infinite feeds and bitmap size.
_SCROLL = """async limit => {
    let y = 0;
    while (y < Math.min(limit, document.documentElement.scrollHeight) - innerHeight) {
        y += Math.floor(innerHeight * .86);
        window.scrollTo({top: y, behavior: 'instant'});
        await new Promise(resolve => setTimeout(resolve, 100));
    }
    window.scrollTo({top: 0, behavior: 'instant'});
    await Promise.race([document.fonts.ready, new Promise(resolve => setTimeout(resolve, 2000))]);
}"""

_DESIGN = r"""() => {
    const colors = new Map(), fonts = new Map();
    function add(map, x) { if (x) map.set(x, (map.get(x) || 0) + 1) }
    const top = m => [...m].sort((a,b) => b[1]-a[1]).slice(0,8).map(row => row[0]);
    for (const el of Array.from(document.body.querySelectorAll('*')).slice(0, 6000).concat(document.body)) {
        if (!el.getClientRects().length) continue;
        const s = getComputedStyle(el);
        for (let color of [s.color,s.backgroundColor]) {
            let rgb = color.match(/^rgb\((\d+), (\d+), (\d+)\)$/);
            if (rgb) add(colors, '#' + rgb.slice(1).map(n => (+n).toString(16).padStart(2,'0')).join(''));
        }
        if ([...el.childNodes].some(n => n.nodeType===3 && n.textContent.trim()))
            add(fonts, s.fontFamily.split(',')[0].replace(/['"]/g, '').trim().slice(0, 70));
    }
    return {colors:top(colors), fonts:top(fonts), width:innerWidth, height:document.documentElement.scrollHeight};
}"""


async def render_page(url, with_design, *, fetcher_type=PublicFetcher):
    """One navigation supplies the HTML, picture and offline resources together."""
    URLClassifier.validate(url)
    # An IP may be shared by unrelated HTTPS origins. Do not reuse a TLS
    # connection established with one SNI for another host at the same IP.
    limits = httpx.Limits(max_keepalive_connections=0)
    async with async_playwright() as playwright, httpx.AsyncClient(timeout=10, trust_env=False, limits=limits) as client:
        fetcher = fetcher_type(client)
        options = dict(headless=True, chromium_sandbox=True,
                       args=['--disable-background-networking', '--disable-quic',
                             '--proxy-server=http://127.0.0.1:1', '--proxy-bypass-list=<-loopback>'])
        try:
            browser = await playwright.chromium.launch(channel='msedge', **options)
        except BrowserError:
            try:
                browser = await playwright.chromium.launch(**options)
            except BrowserError as exc:
                raise PageError('Instale o Edge ou execute python -m playwright install chromium.') from exc
        try:
            context = await browser.new_context(viewport={'width': 1440, 'height': 900},
                    service_workers='block', accept_downloads=False, locale='pt-BR', reduced_motion='reduce')
            page = await context.new_page()
            page.set_default_timeout(10000)
            resources = {}
            failure = []
            document = await fetcher.get(url, 'document', {
                'user-agent': await page.evaluate('navigator.userAgent'), 'accept': 'text/html,application/xhtml+xml',
                'accept-language': 'pt-BR,pt;q=0.9,en;q=0.7'})
            initial = True

            async def intercept(route):
                nonlocal initial
                req = route.request
                kind = req.resource_type
                try:
                    if req.method != 'GET' or kind not in ('document', 'stylesheet', 'font', 'script', 'image', 'xhr', 'fetch'):
                        return await route.abort()
                    if kind == 'document':
                        if not initial or req.frame != page.main_frame:
                            return await route.abort()
                        initial = False
                        resource = document
                    else:
                        resource = await fetcher.get(req.url, kind, req.headers)
                        if with_design and kind in ('stylesheet', 'font', 'script', 'image'):
                            resources[req.url] = resource
                    await route.fulfill(status=200, headers=resource.headers, body=resource.body)
                except (OSError, ValueError, httpx.HTTPError, BrowserError) as exc:
                    if kind in ('stylesheet', 'font', 'image', 'script'):
                        fetcher.missing += 1
                    if kind == 'document':
                        failure.append(exc)
                    try:
                        await route.abort()
                    except BrowserError:
                        pass

            async def close_socket(ws):
                await ws.close()

            await context.route('**/*', intercept)
            await context.route_web_socket('**/*', close_socket)
            await page.goto(document.url, wait_until='domcontentloaded', timeout=35000)
            if failure or initial:
                raise PageError('Não foi possível carregar a página pública.')
            await page.wait_for_timeout(650)
            await page.evaluate(_SCROLL, MAX_HEIGHT)
            try:
                await page.wait_for_load_state('networkidle', timeout=3500)
            except BrowserError:
                pass  # Analytics and polling often keep the network active.
            await page.evaluate("""() => {
                for (const img of document.images) {
                    if (img.currentSrc) img.setAttribute('data-brain-src', img.currentSrc);
                }
            }""")
            result = RenderedPage(document.url, await page.title(), await page.content(),
                                  await page.evaluate('document.baseURI'), resources)
            if len(result.html) > 16_000_000:
                raise PageError('O HTML renderizado excedeu o limite de 16 milhões de caracteres.')
            if with_design:
                result.design = await page.evaluate(_DESIGN)
                height = result.design['height']
                if height > MAX_HEIGHT:
                    result.warnings.append('Prévia limitada aos primeiros 30.000 pixels de altura.')
                try:
                    result.screenshot = await page.screenshot(type='jpeg', quality=88, animations='disabled',
                        full_page=True, clip={'x': 0, 'y': 0, 'width': 1440, 'height': min(MAX_HEIGHT, height)})
                except BrowserError:
                    result.warnings.append('A prévia visual não pôde ser gerada.')
            if fetcher.missing:
                result.warnings.append(f'Falhas ao carregar imagens, estilos, fontes ou scripts: {fetcher.missing}.')
            if fetcher.count > MAX_REQUESTS or fetcher.size >= MAX_TOTAL:
                result.warnings.append('Limite de download atingido. Alguns recursos podem faltar.')
            return result
        finally:
            await browser.close()


def load_page(url, with_design):
    async def capture():
        async with asyncio.timeout(95):
            return await render_page(url, with_design)
    try:
        return asyncio.run(capture())
    except PageError:
        raise
    except httpx.HTTPStatusError as exc:
        raise PageError(f'A página retornou HTTP {exc.response.status_code}. Verifique o acesso público.') from exc
    except (BrowserError, httpx.HTTPError, OSError, ValueError) as exc:
        raise PageError('Não foi possível carregar a página. Use um link HTML público sem login.') from exc

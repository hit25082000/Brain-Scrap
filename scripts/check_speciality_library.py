"""Check the library UI in a disposable, already running preview."""
import argparse
from pathlib import Path
import re
import tempfile

from playwright.sync_api import expect, sync_playwright


def exercise(page, origin, screens, subject):
    page.goto(origin + '/speciality-audition')
    expect(page.locator('#fixture')).to_be_visible()
    cover = page.get_by_role('button', name=re.compile(re.escape(subject) + r'.*Para revisar', re.I))
    expect(cover).to_be_visible(timeout=120000)
    book_id = cover.get_attribute('data-book')
    menu = page.locator('#curation > summary')
    if not page.locator('#curation').evaluate('(details) => details.open'):
        menu.click()
    card = page.locator('#proposals article').filter(has_text=subject)
    accept = card.get_by_role('button', name='Aceitar', exact=True)
    expect(accept).to_be_disabled()
    card.get_by_role('button', name='Visualizar').click()
    expect(accept).to_be_enabled()
    endpoint = '**/api/speciality-audition/decisions'
    page.route(endpoint, lambda route: route.fulfill(status=409, json={'message': 'Revisão desatualizada de teste.'}))
    with page.expect_request(endpoint) as sent:
        accept.click()
    decision = sent.value.post_data_json
    assert decision['target'] == book_id and len(decision['fingerprint']) == 32
    page.unroute(endpoint)
    menu.click()
    for width in (1024, 360):
        page.set_viewport_size({'width': width, 'height': 930})
        assert page.evaluate('document.documentElement.scrollWidth') == width
        page.screenshot(path=screens / f'estante-{width}.png', full_page=True)
    cover.press('Enter')
    expect(page.get_by_role('heading', name=re.compile(re.escape(subject), re.I))).to_be_visible()
    expect(page.get_by_role('link', name='Abrir no Obsidian')).to_have_count(0)
    expect(page.get_by_role('heading', name='Conexões')).to_be_visible()
    for width in (1024, 360):
        page.set_viewport_size({'width': width, 'height': 930})
        expect(page.get_by_role('heading', name='Por que foi sugerido?')).to_be_visible()
        expect(page.get_by_role('heading', name='Subtópicos')).to_be_visible()
        assert page.locator('.book-explanation li').count() >= 2
        assert page.evaluate('document.documentElement.scrollWidth') == width
        page.screenshot(path=screens / f'leitura-{width}.png', full_page=True)

    # Prove the click itself rechecks access, before the background refresh.
    detail_url = '**/api/speciality-audition/library/' + book_id
    page.route(detail_url, lambda route: route.fulfill(status=404, json={'message': 'Fonte revogada.'}))
    page.evaluate("""() => document.addEventListener('click', event => {
        if (!event.target.closest('#book-content a[href^="obsidian:"]')) return;
        window.revocationClickBlocked = event.defaultPrevented;
        event.preventDefault();
    }, {once: true})""")
    link = page.locator('#book-content a[href^="obsidian:"]').first
    with page.expect_request(detail_url, timeout=1500):
        link.click()
    assert page.evaluate('window.revocationClickBlocked') is True
    expect(page.locator('#book-content a[href^="obsidian:"]')).to_have_count(0)
    page.screenshot(path=screens / 'fonte-revogada.png', full_page=True)
    page.unroute(detail_url)
    page.get_by_role('button', name='Voltar à estante').click()
    expect(cover).to_be_focused()
    page.get_by_label('Buscar na estante').fill(subject)
    expect(page.locator('.book-cover')).to_have_count(1)
    cover.click()
    page.get_by_role('button', name='Revisar fontes').click()
    region = page.locator('.source-editor')
    region.get_by_role('button', name='Excluir vínculo').first.click()
    expect(region.get_by_role('status')).to_have_text('Correção salva neste cofre.')
    page.screenshot(path=screens / 'revisao-360.png', full_page=True)
    page.get_by_role('button', name='Aceitar e salvar').click()
    expect(page.get_by_role('link', name='Abrir no Obsidian')).to_be_visible()
    page.get_by_role('button', name='Voltar à estante').click()
    page.get_by_role('button', name='Criar', exact=True).click()
    page.get_by_label('Título', exact=True).fill('Critérios de pesquisa qualitativa')
    page.get_by_role('button', name='Criar nota').click()
    expect(page.get_by_role('heading', name='Critérios de pesquisa qualitativa')).to_be_visible()
    expect(page.get_by_role('link', name='Abrir no Obsidian')).to_be_visible()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--screenshots', type=Path, required=True)
    parser.add_argument('--extension', action='store_true')
    parser.add_argument('--subject', default='Suculentas')
    args = parser.parse_args()
    origin = f'http://127.0.0.1:{args.port}'
    args.screenshots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright, tempfile.TemporaryDirectory(prefix='library-browser-') as profile:
        extension = Path(__file__).resolve().parents[1] / 'extension'
        flags = [f'--disable-extensions-except={extension}', f'--load-extension={extension}']
        browser = playwright.chromium.launch_persistent_context(
            profile, channel='chromium' if args.extension else 'msedge',
            headless=True, args=flags if args.extension else [], viewport={'width': 1024, 'height': 930})
        try:
            if args.extension:
                worker = browser.service_workers[0] if browser.service_workers else browser.wait_for_event('serviceworker')
                worker.evaluate('(url) => chrome.storage.local.set({ backendUrl: url })', origin)
                popup = browser.new_page()
                popup.set_viewport_size({'width': 390, 'height': 800})
                popup.goto(worker.url.rsplit('/', 1)[0] + '/popup.html')
                card = popup.locator('#speciality-list article').filter(has_text=args.subject)
                expect(card).to_be_visible(timeout=120000)
                card.get_by_role('button', name='Visualizar').click()
                expect(card.get_by_text('Por que foi sugerida?')).to_be_visible()
                popup.screenshot(path=args.screenshots / 'extensao-390.png', full_page=True)
            exercise(browser.pages[0], origin, args.screenshots, args.subject)
        finally:
            browser.close()
    print('Estante, teclado, busca, conexão, revisão, aceite e criação passaram a 360 e 1.024 px.')


if __name__ == '__main__':
    main()

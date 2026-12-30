"""Exercise the real panel and unpacked popup against a fresh --cards preview."""
import argparse
from pathlib import Path
import tempfile

from playwright.sync_api import expect, sync_playwright


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--screenshots', type=Path, required=True)
    parser.add_argument('--chromium', type=Path)
    args = parser.parse_args()
    origin = f'http://127.0.0.1:{args.port}'
    extension = Path(__file__).resolve().parents[1] / 'extension'
    args.screenshots.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='speciality-chromium-') as profile, sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            profile, channel='chromium', executable_path=args.chromium, headless=True,
            viewport={'width': 1024, 'height': 960},
            args=[f'--disable-extensions-except={extension}', f'--load-extension={extension}'])
        try:
            worker = context.service_workers[0] if context.service_workers else context.wait_for_event('serviceworker')
            worker.evaluate('(url) => chrome.storage.local.set({backendUrl: url})', origin)
            panel = context.pages[0]
            panel.goto(origin + '/speciality-audition')
            popup = context.new_page()
            popup.set_viewport_size({'width': 400, 'height': 650})
            popup.goto(worker.url.rsplit('/', 1)[0] + '/popup.html')
            check(panel, popup, 'Escolha as pastas')
            expect(panel.locator('#fixture')).to_be_visible()
            expect(popup.locator('#speciality-fixture')).to_be_visible()
            panel.screenshot(path=args.screenshots / 'painel-inicial.png', full_page=True)
            popup.screenshot(path=args.screenshots / 'extensao-inicial.png', full_page=True)
            expect(panel.locator('#topics')).to_contain_text('Formulários acessíveis')
            panel.locator('#includes').fill('Estudos')
            panel.get_by_role('button', name='Salvar configuração').click()
            popup.reload()
            check(panel, popup, 'a rotina ainda não rodou')
            panel.get_by_role('button', name='Pausar').click()
            expect(panel.locator('#proposals')).to_contain_text('rotina está pausada')
            popup.reload()
            check(panel, popup, 'rotina está pausada')
            panel.get_by_role('button', name='Retomar').click()
            expect(panel.locator('#proposals')).to_contain_text('Busca concluída', timeout=20000)
            popup.reload()
            check(panel, popup, 'quatro fontes distintas')
            panel.screenshot(path=args.screenshots / 'painel-sem-sugestoes.png', full_page=True)
            popup.locator('#speciality-heading').scroll_into_view_if_needed()
            popup.screenshot(path=args.screenshots / 'extensao-sem-sugestoes.png')
            panel.get_by_role('link', name='Configurar cofre').click()
            panel.locator('#includes').fill('Estudos\nLayout responsivo')
            panel.get_by_role('button', name='Salvar configuração').click()
            expect(panel.locator('#proposals')).to_contain_text('configuração atual')
            panel.get_by_role('button', name='Executar agora').click()
            expect(panel.locator('#proposals article')).to_have_count(1, timeout=20000)
            popup.reload()
            for page, selector, name in ((panel, '#proposals', 'painel'), (popup, '#speciality-list', 'extensao')):
                cards = page.locator(selector + ' article')
                expect(cards).to_have_count(1)
                expect(cards).to_contain_text('Criar Layout responsivo')
                expect(cards).not_to_contain_text('Formulários fictícios')
                view = cards.get_by_role('button', name='Visualizar')
                expect(view).to_have_attribute('aria-expanded', 'false')
                expect(cards.get_by_text('Fontes e evidências')).to_be_hidden()
                page.screenshot(path=args.screenshots / f'{name}-recolhido.png', full_page=True)
                view.press('Enter')
                expect(cards.get_by_role('button', name='Recolher')).to_have_attribute('aria-expanded', 'true')
                expect(cards.get_by_text('Por que foi sugerida?')).to_be_visible()
                expect(cards.get_by_text('Tipografia', exact=False).first).to_be_visible()
                expect(cards.get_by_text('Grade', exact=False).first).to_be_visible()
                cards.screenshot(path=args.screenshots / f'{name}-card-expandido.png')
                cards.get_by_role('button', name='Recolher').click()
                expect(cards.get_by_text('Fontes e evidências')).to_be_hidden()
            panel.set_viewport_size({'width': 380, 'height': 820})
            expect(panel.get_by_role('heading', name='Sugestões da rotina')).to_be_visible()
            assert panel.evaluate('document.documentElement.scrollWidth === innerWidth')
            panel.screenshot(path=args.screenshots / 'painel-estreito.png', full_page=True)
            expect(panel.locator('#proposals').get_by_role('button', name='Aceitar')).to_be_visible()
            expect(popup.locator('#speciality-list').get_by_role('button', name='Aceitar')).to_have_count(0)
            with context.expect_page() as managed:
                popup.get_by_role('link', name='Gerenciar').click()
            expect(managed.value.get_by_role('heading', name='Sugestões da rotina')).to_be_visible()
            panel.get_by_role('button', name='Formulários acessíveis').click()
            reference = panel.get_by_role('link', name='Abrir no Obsidian').first
            reference.focus()
            panel.wait_for_timeout(4500)
            expect(reference).to_be_focused()
            panel.get_by_role('link', name='Configurar cofre').click()
            panel.locator('#includes').fill('')
            panel.get_by_role('button', name='Salvar configuração').click()
            expect(panel.locator('#proposals')).to_contain_text('Escolha as pastas')
            popup.reload()
            check(panel, popup, 'Escolha as pastas')
            expect(panel.locator('#proposals article')).to_have_count(0)
            expect(popup.locator('#speciality-list article')).to_have_count(0)
            panel.locator('#includes').fill('Estudos\nLayout responsivo')
            panel.get_by_role('button', name='Salvar configuração').click()
            panel.get_by_role('button', name='Executar agora').click()
            expect(panel.get_by_role('heading', name='Criar Layout responsivo')).to_be_visible()
        finally:
            context.close()
    print('Painel e popup real: escopo ausente, rotina inédita/pausada, zero propostas e um card expansível verificados.')


def check(panel, popup, text):
    expect(panel.locator('#proposals')).to_contain_text(text, ignore_case=True)
    expect(popup.locator('#speciality-list')).to_contain_text(text, ignore_case=True)


if __name__ == '__main__':
    main()

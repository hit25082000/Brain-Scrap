"""Brain-Scrap command-line and Windows background runtime."""
import argparse
import json
import logging
import subprocess
import sys
import threading
import webbrowser
import urllib.error
import urllib.request
from urllib.parse import quote

from pathlib import Path

from .config import data_dir


def ensure_output_streams():
    """pythonw supplies no standard streams; uvicorn expects usable streams."""
    if sys.stdout is None or sys.stderr is None:
        directory = data_dir() / 'logs'
        directory.mkdir(parents=True, exist_ok=True)
        log = (directory / 'brain_scrap.log').open('a', encoding='utf-8', buffering=1)
        if sys.stdout is None:
            sys.stdout = log
        if sys.stderr is None:
            sys.stderr = log


def _capture_active_url(capture, notify):
    result = capture()
    if not result.url:
        notify('Brain-Scrap', result.error or 'Could not capture the active tab')
        return None
    notify('Brain-Scrap', 'Capturing current tab')
    return result.url


def _transcript_page(base, active_url=None):
    from .transcription.quick import video_source
    page = base + '/transcricao'
    if active_url:
        try:
            return page + '#url=' + quote(video_source(active_url).url, safe='')
        except ValueError:
            pass
    return page


def _dispatch_choice(pipeline, base, key, mode, source):
    if mode == 'quick_note':
        return webbrowser.open(base + '/nota-rapida')
    if mode == 'transcript':
        return webbrowser.open(_transcript_page(base, source))
    from .scrapers import URLClassifier
    URLClassifier.validate(source)
    if mode == 'auto':
        return pipeline.submit_url(source, 'hotkey' if key else 'tray', trigger_key=key)
    return pipeline.submit_page(source, mode, trigger_key=key)


def _extra_bindings_for_desktop(desktop, open_menu, open_transcript, open_quick_chat, trigger_translation):
    bindings = {}
    for key, handler in (
        (desktop.menu_hotkey.strip(), open_menu),
        (desktop.quick_chat_hotkey.strip(), open_quick_chat),
        (desktop.transcript_hotkey.strip(), open_transcript),
        (desktop.translation_hotkey.strip(), trigger_translation),
    ):
        if key:
            bindings.setdefault(key, handler)
    return bindings


def main(argv=None):
    ensure_output_streams()
    transcription_logger = logging.getLogger('brain_scrap.transcription.providers')
    if not transcription_logger.handlers:
        transcription_logger.addHandler(logging.StreamHandler(sys.stderr))
    transcription_logger.setLevel(logging.INFO)
    transcription_logger.propagate = False
    parser = argparse.ArgumentParser(description='Capture sources into your second brain')
    parser.add_argument('--open', action='store_true', help='Open the dashboard on startup')
    parser.add_argument('--headless-server', action='store_true', help='Run only the web server')
    parser.add_argument('--port', type=int, help='Dashboard port (default from settings)')
    parser.add_argument('--install-explorer-menu', action='store_true', help='Install the Explorer right-click capture option')
    parser.add_argument('--uninstall-explorer-menu', action='store_true', help='Remove the Explorer right-click capture option')
    parser.add_argument('--install-win11-menu', action='store_true', help='Install the modern Windows 11 Explorer context menu option')
    parser.add_argument('--uninstall-win11-menu', action='store_true', help='Remove the modern Windows 11 Explorer context menu option')
    commands = parser.add_subparsers(dest='command')
    capture = commands.add_parser('capture', help='Capture a URL immediately')
    capture.add_argument('url')
    send_file = commands.add_parser('send-file', help='Capture a local file immediately')
    send_file.add_argument('path')
    commands.add_parser('test-setup', help='Check local configuration')
    args = parser.parse_args(argv)
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error('--port must be between 1 and 65535')

    from .pipeline import CapturePipeline, SettingsStore
    from .secrets import SecretStore
    from .db import JobStore
    from .models import JobStatus

    settings_store = SettingsStore()
    settings = settings_store.load()
    if args.install_win11_menu or args.uninstall_win11_menu:
        from .desktop.win11_menu import install_win11_menu, uninstall_win11_menu
        result = install_win11_menu() if args.install_win11_menu else uninstall_win11_menu()
        print(json.dumps(result))
        return 0
    if args.install_explorer_menu or args.uninstall_explorer_menu:
        from .desktop.explorer_menu import install_explorer_menu, uninstall_explorer_menu
        if args.install_explorer_menu:
            result = install_explorer_menu(Path(__file__).resolve().parents[2], data_dir())
            print(json.dumps({'installed': True, 'icon': result['icon']}))
        else:
            uninstall_explorer_menu()
            print(json.dumps({'installed': False}))
        return 0
    secrets = SecretStore()
    jobs = JobStore()
    pipeline = CapturePipeline(settings_store, secrets, jobs)
    if args.command:
        try:
            if args.command == 'test-setup':
                print(json.dumps(pipeline.test_connections(), indent=2))
                return 0
            if args.command == 'send-file':
                port = args.port or settings.desktop.api_port
                base = f'http://127.0.0.1:{port}'
                try:
                    with urllib.request.urlopen(base + '/api/health', timeout=1):
                        running = True
                except (urllib.error.URLError, TimeoutError, OSError):
                    running = False
                if running:
                    request = urllib.request.Request(base + '/api/capture-file', data=json.dumps({'path': args.path, 'trigger': 'explorer'}).encode(), headers={'Content-Type': 'application/json'}, method='POST')
                    with urllib.request.urlopen(request, timeout=10) as response:
                        print(response.read().decode('utf-8'))
                    return 0
                job = pipeline.capture_file(args.path, 'explorer')
                try:
                    from .desktop.notifications import notify_capture
                    from .desktop import BrainCursorFlasher
                    if settings.desktop.show_cursor_feedback:
                        BrainCursorFlasher().flash()
                    if job.status == JobStatus.completed:
                        if settings.desktop.show_notifications:
                            if job.stage_message == 'duplicate_skipped':
                                notify_capture('Já salvo (duplicata ignorada)', job.title or 'A nota existente continua disponível', job.deep_link)
                            else:
                                notify_capture('Capture saved', job.title or 'Your note is ready', job.deep_link)
                    elif settings.desktop.show_notifications:
                        notify_capture('Capture failed', job.error or 'Could not capture file')
                except Exception:
                    logging.getLogger(__name__).warning('Local capture notification unavailable', exc_info=True)
                print(job.model_dump_json(indent=2))
                return 0 if job.status == JobStatus.completed else 1
            job = pipeline.capture_url(args.url, 'cli')
            print(job.model_dump_json(indent=2))
            return 0 if job.status == JobStatus.completed else 1
        finally:
            pipeline.shutdown()

    from .desktop.tray import SingleInstanceGuard, BrainScrapTrayApp
    from .desktop.hotkeys import HotkeyManager
    from .desktop.selection import SelectionTranslator
    from .desktop.quick_chat_launcher import QuickChatLauncher
    from .desktop.capture_menu import choose
    from .desktop.autostart import AutostartManager
    from .desktop.notifications import notify_capture, notify_transcript
    from .desktop.url_capture import capture_active_browser_url
    from .desktop.server import create_app
    from .desktop import BrainCursorFlasher
    import uvicorn

    port = args.port or settings.desktop.api_port
    url = f'http://127.0.0.1:{port}'
    guard = SingleInstanceGuard()
    if not guard.acquire():
        if args.open:
            webbrowser.open(url)
        pipeline.shutdown()
        return 0
    server = None
    thread = None
    hotkeys = None
    translator = SelectionTranslator()
    quick_chat = QuickChatLauncher()
    cursor_flasher = BrainCursorFlasher()
    try:
        jobs.recover_interrupted_jobs()
        pipeline.recover_pending_notes()
        pythonw = Path(sys.prefix) / 'Scripts' / 'pythonw.exe'
        auto = AutostartManager(command=subprocess.list2cmdline([str(pythonw), '-m', 'brain_scrap']))
        tray = None

        def notify(title, message, link=None):
            if settings_store.load().desktop.show_notifications:
                notify_capture(title, message, link, tray.icon if tray else None)

        def active_url():
            return _capture_active_url(
                lambda: capture_active_browser_url(settings_store.load().desktop.fallback_clipboard_capture), notify)

        def show_cursor_feedback():
            try:
                if settings_store.load().desktop.show_cursor_feedback:
                    cursor_flasher.flash()
            except Exception:
                logging.getLogger(__name__).warning('Cursor feedback unavailable', exc_info=True)

        def capture_active(key=None):
            show_cursor_feedback()
            captured = active_url()
            if captured:
                pipeline.submit_url(captured, 'hotkey' if key else 'tray', trigger_key=key)

        def open_transcript(_key):
            captured = capture_active_browser_url(settings_store.load().desktop.fallback_clipboard_capture)
            webbrowser.open(_transcript_page(url, captured.url))

        menu_lock = threading.Lock()

        def open_menu(key=None):
            if not menu_lock.acquire(blocking=False):
                return

            def select_capture():
                source = ''
                try:
                    # Freeze the URL before the chooser takes focus from the browser.
                    if key:
                        source = capture_active_browser_url(settings_store.load().desktop.fallback_clipboard_capture).url or ''
                    result = choose(source)
                    if result:
                        mode, target = result
                        if mode != 'transcript':
                            show_cursor_feedback()
                        _dispatch_choice(pipeline, url, key, mode, target)
                except ValueError:
                    notify('Captura indisponível', 'Informe o link HTTP ou HTTPS de uma página pública.')
                except (OSError, subprocess.SubprocessError):
                    webbrowser.open(url + '/#capturar=' + quote(source, safe=''))
                finally:
                    menu_lock.release()

            threading.Thread(target=select_capture, daemon=True, name='quick-chooser').start()

        def extra_bindings():
            desktop = settings_store.load().desktop
            translator.configure(desktop)
            return _extra_bindings_for_desktop(
                desktop, open_menu, open_transcript, quick_chat.trigger, translator.trigger
            )

        def on_job(job):
            if tray:
                tray.set_state('success' if job.status == JobStatus.completed else 'error' if job.status == JobStatus.failed else 'busy')
            if job.status == JobStatus.completed:
                if job.page_mode:
                    title = 'Referência salva com avisos' if job.page_warnings else 'Página salva no Obsidian'
                    notify(title, job.title or job.url, job.deep_link)
                    return
                if (job.trigger == 'hotkey' and job.transcription_used and job.saved_path
                        and job.storage_id == 'obsidian' and settings_store.load().desktop.show_notifications):
                    notify_transcript(job, lambda: notify('Captura concluída', job.title or 'Nota salva', job.deep_link))
                    return
                if job.stage_message == 'duplicate_skipped':
                    notify('Já salvo (duplicata ignorada)', job.title or 'A nota existente continua disponível', job.deep_link)
                elif job.stage_message == 'instagram_audio_unavailable':
                    notify('Captura parcial', 'Legenda salva; não foi possível transcrever o áudio do reel.', job.deep_link)
                elif job.stage_message == 'partial_content':
                    notify('Captura parcial', 'Confira a publicação original para conteúdo adicional.', job.deep_link)
                else:
                    notify('Capture saved', job.title or 'Your note is ready', job.deep_link)
            elif job.status == JobStatus.failed:
                notify('Capture failed', job.error or 'Open the dashboard for details')

        if not args.headless_server:
            hotkeys = HotkeyManager(settings.hotkeys, capture_active, extra_bindings=extra_bindings)
            hotkeys.start()
            tray = BrainScrapTrayApp(on_capture=capture_active, on_menu=open_menu, on_quick_chat=quick_chat.trigger,
                dashboard_url=url,
                domain_folder=Path(settings.obsidian.vault_path) / settings.obsidian.target_folder,
                autostart=auto, settings_store=settings_store, on_quit=lambda: setattr(server, 'should_exit', True))
            pipeline.add_listener(on_job)
        def request_shutdown():
            server.should_exit = True
            if tray and tray.icon:
                tray.icon.stop()

        app = create_app(pipeline, settings_store, secrets, jobs, hotkeys, active_url, auto, shutdown_fn=request_shutdown, cursor_feedback_fn=show_cursor_feedback)
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_config=None))
        if args.open:
            webbrowser.open(url)
        if args.headless_server:
            server.run()
        else:
            thread = threading.Thread(target=server.run, daemon=True, name='brain-scrap-server')
            thread.start()
            tray.run()
    finally:
        if server:
            server.should_exit = True
        if thread:
            thread.join(timeout=10)
        try:
            if hotkeys:
                hotkeys.stop()
        finally:
            quick_chat.stop()
            translator.stop()
            cursor_flasher.restore()
        pipeline.shutdown()
        guard.release()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

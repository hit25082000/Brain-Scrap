"""Windows selection reader and lifetime of the isolated Tk process."""
import logging
import subprocess
import sys

from ..translation import MAX_CHARS


def selected_text(auto, point=None):
    """Read only the active text range. No synthetic keystrokes or clipboard access."""
    control = auto.GetFocusedControl()
    if not control or control.IsPassword:
        return ''
    if point is not None:
        control = auto.ControlFromPoint(*point)
    for _ in range(20):
        if not control or control.IsPassword:
            break
        pattern = control.GetPattern(auto.PatternId.TextPattern)
        if pattern:
            ranges = pattern.GetSelection()
            if len(ranges) != 1:
                return ''
            selection = ranges[0]
            if point is not None:
                x, y = point
                if not any(r.left - 14 <= x <= r.right + 14 and r.top - 10 <= y <= r.bottom + 10
                           for r in selection.GetBoundingRectangles()):
                    return ''
            return selection.GetText(MAX_CHARS + 1) or ''
        control = control.GetParentControl()
    return ''


class SelectionTranslator:
    """Called from the hotkey loop. Only control messages cross the pipe."""
    process = None

    def configure(self, desktop):
        self.suggest = desktop.suggest_translation
        self.provider = desktop.translation_provider
        if self.suggest or desktop.translation_hotkey:
            self._send('settings')
        else:
            self.stop()

    def trigger(self, _key):
        self._send('translate')

    def _send(self, command):
        try:
            if self.process is None or self.process.poll() is not None:
                self.process = subprocess.Popen(
                    [sys.executable, '-m', 'brain_scrap.desktop.translation_popup'],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            self.process.stdin.write(f'{command} {int(self.suggest)} {self.provider}\n'.encode())
            self.process.stdin.flush()
        except OSError:
            logging.getLogger(__name__).warning('Could not start selection translator')

    def stop(self):
        if self.process:
            try:
                self.process.stdin.close()
                self.process.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                self.process.terminate()
            self.process = None

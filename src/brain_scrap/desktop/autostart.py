"""Current-user Windows startup registration."""
import subprocess
import sys

class AutostartManager:
    def __init__(self, app_name="Brain-Scrap Community", command=None, backend=None):
        if backend is None:
            import winreg as backend
        self.backend = backend
        self.app_name = app_name
        self.command = command or subprocess.list2cmdline([sys.executable, "-m", "brain_scrap.desktop"])
        self.path = r"Software\Microsoft\Windows\CurrentVersion\Run"

    def is_enabled(self):
        b = self.backend
        try:
            with b.OpenKey(b.HKEY_CURRENT_USER, self.path, 0, b.KEY_READ) as key:
                return b.QueryValueEx(key, self.app_name)[0] == self.command
        except FileNotFoundError: return False

    def set_enabled(self, enabled):
        b = self.backend
        with b.CreateKeyEx(b.HKEY_CURRENT_USER, self.path, 0, b.KEY_SET_VALUE) as key:
            if enabled: b.SetValueEx(key, self.app_name, 0, b.REG_SZ, self.command)
            else:
                try: b.DeleteValue(key, self.app_name)
                except FileNotFoundError: pass

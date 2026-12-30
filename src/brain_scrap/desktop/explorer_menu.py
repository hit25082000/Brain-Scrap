"""Install the per-user Windows Explorer context menu entry."""
from pathlib import Path

from PIL import Image, ImageDraw

KEY = r'Software\Classes\*\shell\BrainScrapCommunitySendTo'
LABEL = 'Enviar para Segundo Cérebro'


class WindowsRegistry:
    def __init__(self):
        import winreg
        self.winreg = winreg

    def set_value(self, key, name, value):
        with self.winreg.CreateKeyEx(self.winreg.HKEY_CURRENT_USER, key, 0, self.winreg.KEY_SET_VALUE) as handle:
            self.winreg.SetValueEx(handle, name, 0, self.winreg.REG_SZ, str(value))

    def get_value(self, key, name=''):
        try:
            with self.winreg.OpenKey(self.winreg.HKEY_CURRENT_USER, key, 0, self.winreg.KEY_READ) as handle:
                return self.winreg.QueryValueEx(handle, name)[0]
        except FileNotFoundError:
            return None

    def delete_tree(self, key):
        def remove(current):
            try:
                with self.winreg.OpenKey(self.winreg.HKEY_CURRENT_USER, current, 0, self.winreg.KEY_READ | self.winreg.KEY_WRITE) as handle:
                    while True:
                        try:
                            child = self.winreg.EnumKey(handle, 0)
                        except OSError:
                            break
                        remove(current + '\\' + child)
                self.winreg.DeleteKey(self.winreg.HKEY_CURRENT_USER, current)
            except FileNotFoundError:
                pass
        remove(key)


def create_icon(path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    size = 64
    image = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((3, 3, 61, 61), radius=15, fill='#7665d8')
    draw.arc((13, 15, 34, 47), 90, 290, fill='white', width=4)
    draw.arc((30, 15, 51, 47), 250, 90, fill='white', width=4)
    draw.line((32, 15, 32, 48), fill='white', width=3)
    draw.line((18, 28, 25, 31, 25, 38), fill='white', width=2)
    draw.line((46, 28, 39, 31, 39, 38), fill='white', width=2)
    image.save(path, format='ICO', sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
    return path


def install_explorer_menu(project_root, data_dir, label=LABEL, registry_writer=None):
    writer = registry_writer or WindowsRegistry()
    root = Path(project_root).resolve()
    icon = create_icon(Path(data_dir) / 'assets' / 'brain_scrap.ico')
    command = f'"{root / ".venv" / "Scripts" / "pythonw.exe"}" -m brain_scrap send-file "%1"'
    writer.set_value(KEY, '', label)
    writer.set_value(KEY, 'Icon', str(icon))
    writer.set_value(KEY + r'\command', '', command)
    return {'key': KEY, 'command': command, 'icon': str(icon)}


def uninstall_explorer_menu(registry_writer=None):
    writer = registry_writer or WindowsRegistry()
    writer.delete_tree(KEY)


def is_explorer_menu_installed(registry_reader=None):
    reader = registry_reader or WindowsRegistry()
    return bool(reader.get_value(KEY + r'\command'))

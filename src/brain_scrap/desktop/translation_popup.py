"""Cursor suggestion and transient translation window in a dedicated Tk event loop."""
import ctypes
from ctypes import wintypes
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk

from ..translation import LANGUAGES, MAX_CHARS, TranslationError, sign_in, translate
from .selection import selected_text

BG, PANEL, BORDER = '#1b1a21', '#27252f', '#4c455f'
FG, MUTED, ACCENT = '#f5f2fc', '#bdb7cd', '#c7b3ff'
FONT = ('Segoe UI', 10)
DETECT, SMART = 'Detectar idioma', 'Automático'
PROVIDERS = {'OpenAI API': 'openai', 'ChatGPT': 'chatgpt'}


def place(window, point, monitors):
    window.update_idletasks()
    w, h = window.winfo_reqwidth(), window.winfo_reqheight()
    x, y = point
    screen = next((r for r in monitors if r.left <= x < r.right and r.top <= y < r.bottom), monitors[0])
    left = max(screen.left + 6, min(x + 10, screen.right - w - 8))
    top = y + 20 if y + h + 80 < screen.bottom else max(screen.top + 6, y - h - 14)
    window.geometry(f'+{left}+{top}')
    window.deiconify()
    window.lift()


def button(parent, text, action, primary=False):
    return tk.Button(parent, text=text, command=action, cursor='hand2', relief='flat', bd=0,
                     font=('Segoe UI', 10, 'bold' if primary else 'normal'), padx=10, pady=4,
                     fg=BG if primary else FG, bg=ACCENT if primary else PANEL,
                     activeforeground=BG, activebackground='#ded1ff', disabledforeground='#888292')


def dropdown(parent, values, initial, callback, width):
    combo = ttk.Combobox(parent, values=values, width=width, state='readonly', font=FONT)
    combo.set(initial)
    combo.bind('<<ComboboxSelected>>', lambda _: callback())
    return combo


class Dialog:
    def __init__(self, root, text, provider):
        self.version = 0
        self.pending = None
        self.results = queue.SimpleQueue()
        self.window = win = tk.Toplevel(root, bg=BG, highlightbackground=BORDER, highlightthickness=1)
        win.withdraw()
        win.title('Brain-Scrap · Tradução')
        win.overrideredirect(True)
        win.attributes('-topmost', True)
        win.bind('<Escape>', lambda _: win.destroy())
        body = tk.Frame(win, bg=BG, padx=14, pady=10)
        body.pack()
        header = tk.Frame(body, bg=BG)
        header.pack(fill='x')
        title = tk.Label(header, text='Tradução', fg=FG, bg=BG, font=('Segoe UI', 12, 'bold'))
        title.pack(side='left')
        button(header, '✕', win.destroy).pack(side='right')
        self.provider = dropdown(header, tuple(PROVIDERS), 'ChatGPT' if provider == 'chatgpt' else 'OpenAI API',
                                 self.refresh, 12)
        self.provider.pack(side='right', padx=8)
        row = tk.Frame(body, bg=BG)
        row.pack(fill='x', pady=(12, 7))
        self.source = dropdown(row, (DETECT, *LANGUAGES), DETECT, self.refresh, 19)
        self.source.pack(side='left', expand=True, fill='x')
        self.swap = button(row, '⇄', self.reverse)
        self.swap.configure(font=('Segoe UI Symbol', 14), pady=0)
        self.swap.pack(side='left', padx=7)
        self.auto_target = True
        self.target = dropdown(row, (SMART, *LANGUAGES), SMART, self.change_target, 19)
        self.target.pack(side='left', expand=True, fill='x')
        self.original = tk.Text(body, wrap='word', bg=PANEL, fg=MUTED, font=FONT, width=49, height=3 if len(text) > 90 else 2,
                                padx=9, pady=7, relief='flat', insertbackground=FG, exportselection=False)
        self.original.pack(fill='x')
        self.original.insert('1.0', text)
        self.original.edit_modified(False)
        self.original.bind('<<Modified>>', self.edited)
        self.original.bind('<Control-Return>', lambda _: self.refresh() or 'break')
        self.status = tk.Label(body, fg=ACCENT, bg=BG, anchor='w', justify='left', font=('Segoe UI', 9))
        self.status.pack(fill='x', pady=(8, 2))
        self.output = tk.Text(body, wrap='word', bg=BG, fg=FG, font=('Segoe UI', 12), width=41, height=6 if len(text) > 90 else 3,
                              relief='flat', state='disabled', exportselection=False)
        self.output.pack(fill='x')
        footer = tk.Frame(body, bg=BG)
        footer.pack(fill='x', pady=(9, 0))
        self.login = button(footer, 'Entrar com ChatGPT', self.connect)
        self.copy = button(footer, 'Copiar', self.copy_result, True)
        self.copy.pack(side='right')
        self.submit = button(footer, 'Traduzir', self.refresh)
        self.submit.pack(side='right', padx=6)
        self.refresh()
        win.after(60, self.poll)

    def display(self, status, output='', success=False):
        self.status.configure(text=status)
        self.output.configure(state='normal')
        self.output.delete('1.0', 'end')
        self.output.insert('1.0', output)
        self.output.configure(state='disabled')
        self.copy.configure(state='normal' if success else 'disabled', text='Copiar')
        self.submit.configure(state='normal')
        self.swap.configure(state='normal' if success and self.detected in LANGUAGES else 'disabled')

    def invalidate(self):
        self.version += 1
        if self.pending:
            self.window.after_cancel(self.pending)
            self.pending = None

    def edited(self, _event):
        if self.original.edit_modified():
            self.original.edit_modified(False)
            self.invalidate()
            self.display('Ctrl + Enter para traduzir o texto editado')

    def change_target(self):
        self.auto_target = self.target.get() == SMART
        self.refresh()

    def refresh(self):
        self.invalidate()
        provider = PROVIDERS[self.provider.get()]
        if provider == 'chatgpt':
            self.login.pack(side='left')
        else:
            self.login.pack_forget()
        text = self.original.get('1.0', 'end-1c').strip()
        if not text:
            self.display('Cole um trecho acima e pressione Ctrl + Enter.')
            return
        source = self.source.get()
        if source not in LANGUAGES:
            self.source.set(DETECT)
        if self.auto_target:
            self.target.set(SMART)
        self.display('Traduzindo…')
        self.submit.configure(state='disabled')
        self.pending = self.window.after(180, self.start, translate, text,
            source if source in LANGUAGES else 'auto', 'auto' if self.auto_target else self.target.get(), provider)

    def connect(self):
        self.invalidate()
        self.login.configure(state='disabled')
        self.display('Conclua o login no navegador…')
        self.start(sign_in)

    def start(self, action, *args):
        self.pending = None
        version, results = self.version, self.results

        def run():
            try:
                result = action(*args)
            except TranslationError as exc:
                result = str(exc)
            except Exception:
                result = 'Confira a instalação do Codex e a conexão. Tente novamente.'
            results.put((version, action, result))

        threading.Thread(target=run, daemon=True).start()

    def poll(self):
        while not self.results.empty():
            version, action, result = self.results.get()
            if action is sign_in:
                self.login.configure(state='normal')
            if version != self.version:
                continue
            if isinstance(result, str):
                self.display('Não foi possível concluir', result)
            elif action is sign_in:
                self.refresh()
            else:
                auto = self.source.get() == DETECT
                self.detected = result.detected if auto else self.source.get()
                self.destination = self.target.get()
                if self.destination == SMART:
                    self.destination = LANGUAGES[1] if self.detected.casefold().startswith('portugu') else LANGUAGES[0]
                    self.target.set(self.destination)
                if auto:
                    self.source.set('Auto · ' + self.detected)
                prefix = 'Detectado · ' if auto else ''
                self.display(f'{prefix}{self.detected}  →  {self.destination}', result.translated, True)
        self.window.after(60, self.poll)

    def reverse(self):
        self.original.delete('1.0', 'end')
        self.original.insert('1.0', self.output.get('1.0', 'end-1c'))
        self.original.edit_modified(False)
        self.source.set(self.destination)
        self.target.set(self.detected)
        self.change_target()

    def copy_result(self):
        self.window.clipboard_clear()
        self.window.clipboard_append(self.output.get('1.0', 'end-1c'))
        self.copy.configure(text='Copiado')


def style(root):
    theme = ttk.Style(root)
    theme.theme_use('clam')
    theme.configure('TCombobox', padding=4, arrowcolor=ACCENT, background=PANEL, bordercolor=BORDER,
                    lightcolor=PANEL, darkcolor=PANEL)
    theme.map('TCombobox', fieldbackground=[('readonly', PANEL)], foreground=[('readonly', FG)],
              selectbackground=[('readonly', PANEL)], selectforeground=[('readonly', FG)])
    root.option_add('*TCombobox*Listbox.background', PANEL)
    root.option_add('*TCombobox*Listbox.foreground', FG)
    root.option_add('*TCombobox*Listbox.selectBackground', '#5d468d')


class Assistant:
    """Keep UI Automation off the UI thread and discard obsolete selections."""
    def __init__(self, root, auto):
        self.root, self.auto = root, auto
        self.user = ctypes.windll.user32
        self.user.GetForegroundWindow.restype = wintypes.HWND
        self.messages = queue.SimpleQueue()
        self.reads = queue.SimpleQueue()
        self.suggest = False
        self.down = self.chip = self.dialog = None
        self.last_click = (0, 0, 0)
        self.generation = 0
        threading.Thread(target=self.commands, daemon=True).start()
        threading.Thread(target=self.read_selection, daemon=True).start()
        self.tick()

    def commands(self):
        for line in sys.stdin.buffer:
            self.messages.put(line.decode().split())
        self.messages.put(('stop',))

    def read_selection(self):
        with self.auto.UIAutomationInitializerInThread():
            while True:
                version, window, point, direct = self.reads.get()
                if version != self.generation:
                    continue
                text = ''
                try:
                    if window == self.user.GetForegroundWindow():
                        text = selected_text(self.auto, None if direct else point)
                except Exception:
                    # A control can disappear or refuse accessibility access mid-read.
                    pass
                self.messages.put(('result', version, window, point, direct, text))

    def dismiss(self):
        self.generation += 1
        if self.chip:
            self.chip.destroy()
            self.chip = None

    def request(self, point, direct):
        self.dismiss()
        window = self.user.GetForegroundWindow()
        pid = wintypes.DWORD()
        self.user.GetWindowThreadProcessId(window, ctypes.byref(pid))
        if window and pid.value != os.getpid():
            self.reads.put((self.generation, window, point, direct))

    def show(self, version, window, point, direct, text):
        if version != self.generation or window != self.user.GetForegroundWindow():
            return
        if direct:
            self.open(text if len(text) <= MAX_CHARS else '', point)
            if len(text) > MAX_CHARS:
                self.dialog.display('Trecho muito longo', f'Selecione até {MAX_CHARS} caracteres.')
        elif text.strip() and len(text) <= MAX_CHARS and self.suggest:
            self.owner = window
            self.chip = chip = tk.Toplevel(self.root, bg=BORDER, padx=1, pady=1)
            chip.withdraw()
            chip.overrideredirect(True)
            chip.attributes('-topmost', True)
            button(chip, 'Traduzir', lambda: self.open(text, point)).pack()
            chip.update_idletasks()
            # WS_EX_NOACTIVATE keeps the original application and selection focused.
            hwnd = self.user.GetParent(chip.winfo_id())
            self.user.SetWindowLongW(hwnd, -20, self.user.GetWindowLongW(hwnd, -20) | 0x08000000)
            place(chip, point, self.auto.GetMonitorsRect())
            chip.after(5500, self.dismiss)

    def open(self, text, point):
        self.dismiss()
        if self.dialog and self.dialog.window.winfo_exists():
            self.dialog.window.destroy()
        self.dialog = Dialog(self.root, text, self.provider)
        place(self.dialog.window, point, self.auto.GetMonitorsRect())
        self.dialog.window.focus_force()
        if not text:
            self.dialog.original.focus_set()

    def mouse(self):
        if self.chip and (self.owner != self.user.GetForegroundWindow()
                          or self.user.GetAsyncKeyState(0x1B) & 0x8000):
            self.dismiss()
        pressed = self.user.GetAsyncKeyState(1) & 0x8000
        if pressed and self.down is None:
            point = self.auto.GetCursorPos()
            if self.chip and self.chip.winfo_containing(*point):
                return
            self.dismiss()
            self.down = point
        elif not pressed and self.down:
            x, y = self.auto.GetCursorPos()
            now = time.monotonic()
            last, lx, ly = self.last_click
            dragged = abs(x - self.down[0]) + abs(y - self.down[1]) >= 4
            double = now - last <= self.user.GetDoubleClickTime() / 1000 and abs(lx-x) + abs(ly-y) <= 6
            self.last_click = (now, x, y)
            self.down = None
            if dragged or double:
                self.request((x, y), False)

    def tick(self):
        while not self.messages.empty():
            command, *args = self.messages.get()
            if command == 'stop':
                self.root.destroy()
                return
            if command == 'result':
                self.show(*args)
            else:
                self.suggest = args[0] == '1'
                self.provider = args[1]
                self.dismiss()
                if command == 'translate':
                    self.request(self.auto.GetCursorPos(), True)
        if self.suggest:
            self.mouse()
        self.root.after(25 if self.suggest else 60, self.tick)


if __name__ == '__main__':
    import uiautomation as auto

    root = tk.Tk()
    root.withdraw()
    style(root)
    Assistant(root, auto)
    root.mainloop()

"""Quick chooser. Executed as a small standalone Tk process so hotkeys stay responsive."""
import json
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

OPTIONS = (
    ('both', 'Markdown + design', 'Texto integral, prévia visual e site em ZIP'),
    ('markdown', 'Página em Markdown', 'Todo o conteúdo da página, sem resumo'),
    ('design', 'Referência de design', 'Prévia, cores, fontes e arquivos do site'),
    ('auto', 'Captura automática', 'Nota organizada no Obsidian, como no F9'),
    ('transcript', 'Transcrição rápida', 'Buscar ou transcrever um vídeo rapidamente'),
    ('x_archive', 'Post do X + fotos e comentários', 'Nota e ZIP • respostas via Apify (usa créditos)'),
    ('quick_note', 'Nota rápida', 'Registrar um pensamento no Obsidian'),
)


def choose(url):
    result = subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True,
        input=url.encode('utf-8'), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), timeout=600)
    return json.loads(result.stdout) if result.stdout else None


def build_menu(root, url, submit):
    import tkinter as tk

    bg, panel, selected = '#1b1a21', '#222129', '#372d4d'
    accent, fg, muted = '#c7b3ff', '#f5f2fc', '#bbb5c8'
    root.withdraw()
    root.title('Brain-Scrap · Captura rápida')
    root.resizable(False, False)
    root.attributes('-topmost', True)
    root.configure(bg=bg)
    body = tk.Frame(root, bg=bg, padx=18, pady=14)
    body.pack(fill='both')

    def label(parent, text, size, color, bold=False):
        return tk.Label(parent, text=text, bg=parent['bg'], fg=color, anchor='w', borderwidth=0,
                        font=('Segoe UI', size, 'bold' if bold else 'normal'))

    label(body, 'O que você quer capturar?', 15, fg, True).pack(fill='x')
    entry = tk.Entry(body, font=('Segoe UI', 10), relief='flat', bg='#121216', insertbackground=fg,
                     fg=fg, width=54, highlightthickness=1, highlightcolor=accent, highlightbackground='#443f50')
    entry.insert(0, url)
    entry.pack(fill='x', pady=(10, 5), ipady=6)
    hint = label(body, 'Use um link público. A referência abre sem o seu login.', 9, muted)
    hint.pack(fill='x', pady=(0, 6))
    rows = []
    current = 0

    def select(index):
        nonlocal current
        current = index % len(rows)
        for i, widgets in enumerate(rows):
            for widget in widgets:
                widget.configure(bg=selected if i == current else panel)

    def run(i):
        mode = OPTIONS[i][0]
        value = entry.get().strip()
        try:
            parsed = urlsplit(value)
            valid = parsed.scheme in ('http', 'https') and parsed.hostname and parsed.username is None
        except ValueError:
            valid = False
        if not valid and mode != 'quick_note' and not (mode == 'transcript' and not value):
            hint.configure(text='Cole um link HTTP ou HTTPS para continuar.', fg='#ffb9ba')
            entry.focus_set()
            return
        submit(mode, value)
        root.destroy()

    for i, (_, title, description) in enumerate(OPTIONS):
        row = tk.Frame(body, bg=panel, cursor='hand2', padx=10, pady=7)
        row.pack(fill='x', pady=2)
        row.columnconfigure(1, weight=1)
        number = label(row, str(i + 1), 11, accent, True)
        number.grid(row=0, column=0, rowspan=2, padx=(1, 14))
        name = label(row, title, 11, fg, True)
        name.grid(row=0, column=1, sticky='ew')
        detail = label(row, description, 9, muted)
        detail.grid(row=1, column=1, sticky='ew')
        arrow = label(row, '→', 13, accent)
        arrow.grid(row=0, column=2, rowspan=2, padx=(10, 2))
        widgets = [row, number, name, detail, arrow]
        rows.append(widgets)
        for widget in widgets:
            widget.bind('<Button-1>', lambda _, i=i: run(i))
            widget.bind('<Motion>', lambda _, i=i: select(i) if i != current else None)
    label(body, '↑ ↓  Navegar       Enter  Selecionar       Esc  Fechar', 9, muted).pack(fill='x', pady=(9, 0))
    select(0)
    root.bind('<Escape>', lambda _: root.destroy())
    root.bind('<Return>', lambda _: run(current))
    root.bind('<Up>', lambda _: select(current - 1))
    root.bind('<Down>', lambda _: select(current + 1))
    keys = {str(i + 1): i for i in range(len(OPTIONS))}
    root.bind('<KeyPress>', lambda e: run(keys[e.char]) if e.widget is not entry and e.char in keys else None)
    root.after(595000, root.destroy)
    root.update_idletasks()
    x = (root.winfo_screenwidth() - root.winfo_reqwidth()) // 2
    y = (root.winfo_screenheight() - root.winfo_reqheight()) // 2
    root.geometry(f'+{max(x, 0)}+{max(y, 0)}')
    root.deiconify()
    root.after(60, (root if url else entry).focus_force)
    return entry


if __name__ == '__main__':
    import tkinter as tk

    def send(mode, url):
        sys.stdout.buffer.write(json.dumps([mode, url], ensure_ascii=False).encode('utf-8'))
        sys.stdout.buffer.flush()

    window = tk.Tk()
    build_menu(window, sys.stdin.buffer.read().decode('utf-8'), send)
    window.mainloop()

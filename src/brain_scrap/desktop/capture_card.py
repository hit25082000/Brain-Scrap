"""Short-lived Windows confirmation for a completed video capture."""
import ctypes
from ctypes import wintypes
import sys

from ..config import AppSettings
from ..models import CaptureJob
from ..transcription.quick import job_transcript
from .notifications import open_obsidian_link


def build_card(root, job, text, copy):
    import tkinter as tk

    root.withdraw()
    root.title('Brain-Scrap')
    root.overrideredirect(True)
    root.attributes('-topmost', True)
    bg, fg, accent = '#1b1a21', '#f3f0f8', '#c7b3ff'
    root.configure(bg=bg, highlightthickness=1, highlightbackground='#51435f')
    panel = tk.Frame(root, bg=bg, padx=17, pady=14)
    panel.pack(fill='both')
    font = ('Segoe UI', 10)
    state = 'Já salva' if job.stage_message in ('duplicate_skipped', 'skipped') else 'Captura concluída'
    caption = tk.Label(panel, text='Brain-Scrap  ·  ' + state, fg=accent, bg=bg, font=font, anchor='w')
    caption.grid(row=0, column=0, columnspan=2, sticky='ew')
    title = ' '.join((job.title or 'Vídeo').split())
    tk.Label(panel, text=title if len(title) <= 85 else title[:82] + '…', bg=bg, fg=fg,
             font=(*font, 'bold'), justify='left', anchor='w', wraplength=350).grid(
                 row=1, column=0, columnspan=3, sticky='ew', pady=(5, 13))
    options = dict(font=font, relief='flat', borderwidth=0, cursor='hand2', padx=11, pady=6,
                   activebackground='#deceff', activeforeground='#17121d')
    def copy_text():
        try:
            copy(text)
        except (OSError, tk.TclError):
            caption.configure(text='Área de transferência ocupada. Tente novamente.')
            return
        copy_button.configure(text='Copiada ✓', state='disabled', disabledforeground='#201633')
        root.after(1800, root.destroy)

    copy_button = tk.Button(panel, text='Copiar transcrição', command=copy_text, bg=accent, fg='#201633', **options)
    copy_button.grid(row=2, column=0, sticky='w')
    if job.deep_link and job.deep_link.startswith('obsidian://'):
        tk.Button(panel, text='Abrir no Obsidian', bg='#322d3d', fg=fg,
                  command=lambda: open_obsidian_link(job.deep_link), **options).grid(row=2, column=1, padx=(9, 0))
    tk.Button(panel, text='×', command=root.destroy, bg=bg, fg=fg, **options).grid(row=0, column=2, sticky='e')
    root.bind('<Escape>', lambda _: root.destroy())
    root.after(20000, root.destroy)
    return copy_button


def main():
    import tkinter as tk

    job = CaptureJob.model_validate_json(sys.stdin.buffer.read())
    result = job_transcript(job, AppSettings.load())
    if not result:
        return 1
    root = tk.Tk()
    def copy(text):
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update_idletasks()

    build_card(root, job, result.text, copy)
    root.update_idletasks()
    area = wintypes.RECT(0, 0, root.winfo_screenwidth(), root.winfo_screenheight())
    ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(area), 0)
    left = max(area.left, area.right - root.winfo_reqwidth() - 18)
    top = max(area.top, area.bottom - root.winfo_reqheight() - 18)
    root.geometry(f'+{left}+{top}')
    root.deiconify()
    root.mainloop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

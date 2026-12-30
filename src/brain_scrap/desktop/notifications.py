"""Native Windows capture notifications."""
import os
import subprocess
import sys
import threading
import webbrowser
from xml.sax.saxutils import escape


def notify_transcript(job, fallback):
    """Keep Tk and its event loop separate from the tray and capture workers."""
    def show():
        try:
            result = subprocess.run([sys.executable, '-m', 'brain_scrap.desktop.capture_card'],
                input=job.model_dump_json().encode('utf-8'), stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=40, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if result.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
        fallback()
    threading.Thread(target=show, daemon=True, name='transcript-confirmation').start()

def open_obsidian_link(deep_link):
    if not deep_link or not deep_link.lower().startswith("obsidian://"):
        raise ValueError("Expected an obsidian:// link")
    if hasattr(os, "startfile"): os.startfile(deep_link)
    else: webbrowser.open(deep_link)

def notify_capture(title, message, deep_link=None, tray_icon=None):
    # Pass content via environment, avoiding PowerShell interpolation and command injection.
    xml = '<toast' + ((' activationType="protocol" launch="' + escape(deep_link, {'"': '&quot;'}) + '"') if deep_link and deep_link.startswith('obsidian://') else '') + '><visual><binding template="ToastGeneric"><text>' + escape(title) + '</text><text>' + escape(message) + '</text></binding></visual></toast>'
    script = "$ErrorActionPreference='Stop'; [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null; [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] > $null; $x=New-Object Windows.Data.Xml.Dom.XmlDocument; $x.LoadXml($env:BRAIN_SCRAP_TOAST_XML); $n=[Windows.UI.Notifications.ToastNotification]::new($x); [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Brain-Scrap').Show($n)"
    try:
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], env={**os.environ, "BRAIN_SCRAP_TOAST_XML": xml}, check=True, capture_output=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return True
    except (OSError, subprocess.SubprocessError):
        if tray_icon is not None:
            tray_icon.notify(message, title)
            return True
        return False

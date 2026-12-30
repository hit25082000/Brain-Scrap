from abc import ABC, abstractmethod
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import tempfile
import math

from ..models import TranscriptResult

class TranscriptionProvider(ABC):
    @abstractmethod
    def transcribe(self, audio: Path, language: str = 'auto') -> TranscriptResult: ...

class AudioExtractor:
    """Download and segment audio; yielded paths exist only inside the context."""
    def __init__(self, max_chunk_mb: int = 22):
        if not 0 < max_chunk_mb <= 22:
            raise ValueError('max_chunk_mb must be between 1 and 22')
        self.max_bytes = max_chunk_mb * 1000 * 1000

    @contextmanager
    def extract(self, url: str):
        with tempfile.TemporaryDirectory(prefix='brain-scrap-') as directory:
            root = Path(directory)
            subprocess.run([sys.executable, '-m', 'yt_dlp', '--no-playlist', '-f', 'bestaudio/best', '-o', str(root / 'input.%(ext)s'), '--', url], check=True, capture_output=True)
            inputs = list(root.glob('input.*'))
            if len(inputs) != 1:
                raise RuntimeError('Audio download did not produce one file')
            # 64 kbps CBR with a conservative allowance for container overhead.
            seconds = max(1, int(self.max_bytes * 0.90 * 8 / 64000))
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(inputs[0]), '-vn', '-ac', '1', '-b:a', '64k', '-f', 'segment', '-segment_time', str(seconds), '-reset_timestamps', '1', str(root / 'chunk-%05d.mp3')], check=True, capture_output=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            chunks = sorted(root.glob('chunk-*.mp3'))
            if not chunks or any(p.stat().st_size > self.max_bytes for p in chunks):
                raise RuntimeError('Audio chunks missing or exceed size limit')
            yield chunks

    @contextmanager
    def split_audio_if_needed(self, file_path: str | Path):
        """Normalize a local media file and split it into provider-sized MP3 chunks."""
        with tempfile.TemporaryDirectory(prefix='brain-scrap-audio-') as directory:
            root = Path(directory)
            seconds = max(1, int(self.max_bytes * 0.90 * 8 / 64000))
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file',
                            '-format_whitelist', 'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,wav,ogg,flac,aac',
                            '-i', str(Path(file_path).resolve()), '-vn', '-ac', '1', '-b:a', '64k',
                            '-f', 'segment', '-segment_time', str(seconds), '-reset_timestamps', '1',
                            str(root / 'chunk-%05d.mp3')], check=True, capture_output=True,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            chunks = sorted(root.glob('chunk-*.mp3'))
            if not chunks or any(p.stat().st_size > self.max_bytes for p in chunks):
                raise RuntimeError('Audio chunks missing or exceed size limit')
            yield chunks

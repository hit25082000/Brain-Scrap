import base64
import logging
from pathlib import Path
import time
import httpx
from .base import AudioExtractor, TranscriptionProvider
from ..models import TranscriptResult, SourceType

logger = logging.getLogger(__name__)

class OpenAITranscriptionProvider(TranscriptionProvider):
    def __init__(self, api_key: str, model: str = 'gpt-transcribe', *, client=None, base_url='https://api.openai.com/v1', provider='openai'):
        self.api_key, self.model, self.base_url, self.provider = api_key, model, base_url.rstrip('/'), provider
        self.client = client or httpx.Client(timeout=120)
    def transcribe(self, audio: Path, language: str = 'auto') -> TranscriptResult:
        data = {'model': self.model}
        if language != 'auto':
            data['languages[]' if self.model == 'gpt-transcribe' else 'language'] = language
        with Path(audio).open('rb') as stream:
            response = self.client.post(self.base_url + '/audio/transcriptions', headers={'Authorization': 'Bearer ' + self.api_key}, data=data, files={'file': (Path(audio).name, stream, 'audio/mpeg')})
        response.raise_for_status()
        obj = response.json()
        if not obj.get('text', '').strip():
            raise ValueError('Empty audio transcript')
        detected = obj.get('languages') or []
        language = obj.get('language') or (detected[0].get('code') if detected else None)
        return TranscriptResult(text=obj['text'], language=language, segments=obj.get('segments', []), source='audio', provider_used=self.provider)

class GroqTranscriptionProvider(OpenAITranscriptionProvider):
    def __init__(self, api_key: str, model='whisper-large-v3-turbo', *, client=None):
        super().__init__(api_key, model, client=client, base_url='https://api.groq.com/openai/v1', provider='groq')

class GeminiTranscriptionProvider(TranscriptionProvider):
    def __init__(self, api_key: str, model='gemini-2.5-flash-lite', *, client=None):
        self.api_key, self.model = api_key, model
        self.client = client or httpx.Client(timeout=120)

    def _generate_content(self, body):
        retryable_statuses = {429, 500, 502, 503, 504}
        for attempt in range(3):
            response = self.client.post(
                f'https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent',
                headers={'x-goog-api-key': self.api_key},
                json=body,
            )
            if response.status_code not in retryable_statuses or attempt == 2:
                response.raise_for_status()
                return response
            time.sleep(0.5 * (2 ** attempt))

    def transcribe_youtube(self, url: str, language: str = 'auto') -> TranscriptResult:
        instruction = 'Transcribe this video verbatim. Return only the transcript.'
        if language != 'auto': instruction += ' Language: ' + language
        body = {'contents': [{'parts': [{'text': instruction}, {'fileData': {'fileUri': url}}]}]}
        response = self._generate_content(body)
        text = response.json()['candidates'][0]['content']['parts'][0]['text']
        if not text.strip(): raise ValueError('Gemini returned an empty transcript')
        return TranscriptResult(text=text, source='audio', provider_used='gemini')

    def transcribe(self, audio: Path, language: str = 'auto') -> TranscriptResult:
        instruction = 'Transcribe this audio verbatim. Return only the transcript.'
        if language != 'auto': instruction += ' Language: ' + language
        body = {'contents':[{'parts':[{'text':instruction}, {'inline_data':{'mime_type':'audio/mpeg','data':base64.b64encode(Path(audio).read_bytes()).decode('ascii')}}]}]}
        response = self._generate_content(body)
        text = response.json()['candidates'][0]['content']['parts'][0]['text']
        return TranscriptResult(text=text, source='audio', provider_used='gemini')

class FasterWhisperProvider(TranscriptionProvider):
    def __init__(self, model='small', **options): self.model, self.options = model, options
    def transcribe(self, audio: Path, language: str = 'auto') -> TranscriptResult:
        from faster_whisper import WhisperModel
        model = WhisperModel(self.model, **self.options)
        segments, info = model.transcribe(str(audio), language=None if language == 'auto' else language)
        items = [{'start': s.start, 'end': s.end, 'text': s.text} for s in segments]
        return TranscriptResult(text=' '.join(s['text'].strip() for s in items), language=info.language, segments=items, source='audio', provider_used='faster-whisper')

class TranscriptionService:
    def __init__(self, provider: TranscriptionProvider | None, mode='captions_first', *, extractor=None, language='auto'):
        if mode not in ('captions_first', 'always_transcribe'): raise ValueError('Invalid transcription mode')
        self.provider, self.mode, self.extractor, self.language = provider, mode, extractor or AudioExtractor(), language
    def transcribe(self, source):
        if self.mode == 'captions_first' and source.raw_transcript and source.raw_transcript.strip():
            return TranscriptResult(text=source.raw_transcript, source='captions', provider_used='captions')
        if self.provider is None: raise ValueError('No transcription API key configured; set GEMINI_API_KEY, GOOGLE_API_KEY, or OPENAI_API_KEY in Settings or the environment')
        if isinstance(self.provider, GeminiTranscriptionProvider) and source.source_type == SourceType.youtube:
            try:
                result = self.provider.transcribe_youtube(source.url, self.language)
                logger.info('Gemini direct YouTube transcription succeeded')
                return result
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
                logger.warning('Gemini direct YouTube transcription failed; falling back to audio extraction')
        if source.source_type == SourceType.file and source.metadata.get('file_path'):
            extract = getattr(self.extractor, 'split_audio_if_needed', None)
            if extract is None:
                raise ValueError('Audio extractor does not support local files')
            target = source.metadata['file_path']
        else:
            extract, target = self.extractor.extract, source.url
        with extract(target) as chunks:
            results = [self.provider.transcribe(chunk, self.language) for chunk in chunks]
        return TranscriptResult(text='\n'.join(r.text for r in results), language=next((r.language for r in results if r.language), None), source='audio', provider_used=results[0].provider_used, segments=[s for r in results for s in r.segments])

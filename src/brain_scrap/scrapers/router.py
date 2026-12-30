from .base import URLClassifier
from .x_scraper import XScraper
from .youtube_scraper import YouTubeScraper
from .instagram_scraper import InstagramScraper
from .web_scraper import WebScraper
from ..config import ScrapingSettings, TranscriptionSettings
from ..models import SourceType

class ScraperRouter:
    def __init__(self, apify=None, settings=None, *, scraping=None, transcription=None):
        scraping = scraping or ScrapingSettings()
        transcription = transcription or TranscriptionSettings()
        self.x = XScraper(apify, settings)
        self.youtube = YouTubeScraper(apify, settings, language=transcription.language, fetch_captions=transcription.mode == 'captions_first')
        self.instagram = InstagramScraper(apify, settings, use_jina=scraping.use_jina_reader, transcribe_reels=scraping.transcribe_instagram_reels)
        self.web = WebScraper(apify, settings, use_jina=scraping.use_jina_reader)
    def scrape(self, url):
        kind = URLClassifier.classify(url)
        return (self.youtube if kind == SourceType.youtube else self.instagram if kind == SourceType.instagram else self.web if kind == SourceType.web else self.x).scrape(url)

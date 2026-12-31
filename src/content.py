"""Article body extraction with trafilatura, falling back to the RSS summary."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Iterable, Optional

from trafilatura import extract

from .http import get as http_get
from .models import Article
from .textutil import truncate

logger = logging.getLogger(__name__)

HTML_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

# A short page that is mostly a cookie wall or third-party embed prompt has no
# article body; trafilatura still extracts the notice, so it must be rejected.
_SHELL_MAX_CHARS = 1200
_SHELL_MARKERS = (
    "this page contains content provided by",
    "we ask for your permission before anything is loaded",
    "accept and continue",
    "manage your cookie",
    "we and our partners use cookies",
    "please accept cookies",
    "enable javascript",
    "want to see this content",
)


def is_consent_shell(text: str) -> bool:
    """True when the extracted text is just a consent wall or embed gate."""
    lowered = (text or "").strip().lower()
    if not lowered or len(lowered) >= _SHELL_MAX_CHARS:
        return False
    matches = sum(1 for marker in _SHELL_MARKERS if marker in lowered)
    return matches >= 2


def fetch_html(url: str, extract_cfg: dict) -> Optional[str]:
    """Download the page HTML as text."""
    response = http_get(
        url,
        timeout=extract_cfg.get("timeout", 15),
        retries=extract_cfg.get("retries", 2),
        user_agent=extract_cfg.get("user_agent", ""),
        accept=HTML_ACCEPT,
    )
    if response is None:
        return None
    if not response.encoding:
        response.encoding = response.apparent_encoding
    return response.text


def extract_text(html: str, url: str, extract_cfg: dict) -> Optional[str]:
    """Run trafilatura on raw HTML; returns None when nothing could be extracted.

    ``fast`` was renamed to ``no_fallback`` in newer trafilatura releases, so we
    try the documented argument first and retry with the new name.
    """
    fast = bool(extract_cfg.get("fast", True))
    common = {
        "url": url,
        "include_comments": False,
        "include_tables": False,
        "favor_recall": bool(extract_cfg.get("favor_recall", True)),
    }
    try:
        return extract(html, fast=fast, **common)
    except TypeError:
        try:
            return extract(html, no_fallback=fast, **common)
        except Exception as exc:  # noqa: BLE001 - extraction must never break the run
            logger.warning("trafilatura failed for %s: %s", url, exc)
            return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("trafilatura failed for %s: %s", url, exc)
        return None


def fetch_with_bpc(url: str, extract_cfg: dict) -> Optional[str]:
    """Second-chance fetch through bpc-fetch for blocked or paywalled pages.

    Disabled unless ``extract.bpc_fetch.enabled`` is set; returns None when the
    optional dependency is missing, the request fails, or the text is unusable.
    """
    bpc_cfg = extract_cfg.get("bpc_fetch") or {}
    if not bpc_cfg.get("enabled"):
        return None
    min_chars = int(extract_cfg.get("min_content_chars", 80))

    try:
        from . import bpcfetch

        result = bpcfetch.fetch_article(url, extract_cfg)
    except Exception as exc:  # noqa: BLE001 - fallback must never break extraction
        logger.warning("bpc-fetch fallback crashed for %s: %s", url, exc)
        return None
    if not result:
        return None

    text = (result.get("text") or "").strip()
    if len(text) < min_chars:
        html = result.get("html") or ""
        text = (extract_text(html, url, extract_cfg) or "").strip() if html else ""
    if len(text) < min_chars or is_consent_shell(text):
        return None
    logger.info(
        "bpc-fetch recovered %s via %s strategy", url, result.get("strategy", "unknown")
    )
    return text


def enrich_article(article: Article, extract_cfg: dict) -> Article:
    """Attach the extracted body.

    When the page body cannot be extracted the article is flagged as failed and
    left without content; it is then dropped instead of being published as an
    RSS-summary stub (``summary`` is only ever a preview, not an article body).
    With ``extract.bpc_fetch.enabled`` a blocked page gets one fallback attempt
    through bpc-fetch before the article is dropped.
    """
    max_chars = int(extract_cfg.get("max_content_chars", 8000))
    min_chars = int(extract_cfg.get("min_content_chars", 80))

    text: Optional[str] = None
    try:
        html = fetch_html(article.link, extract_cfg)
        if html:
            text = extract_text(html, article.link, extract_cfg)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Body fetch crashed for %s: %s", article.link, exc)
        text = None

    if text and len(text.strip()) >= min_chars and not is_consent_shell(text):
        article.content = truncate(text.strip(), max_chars)
        article.extraction_failed = False
        return article

    fallback = fetch_with_bpc(article.link, extract_cfg)
    if fallback:
        article.content = truncate(fallback, max_chars)
        article.extraction_failed = False
        return article

    article.content = ""
    article.extraction_failed = True
    if text and is_consent_shell(text):
        logger.warning("Body of %s is a consent/embed shell, dropping the article", article.link)
    else:
        logger.warning("No extractable body for %s, dropping the article", article.link)
    return article


def enrich_all(articles: Iterable[Article], extract_cfg: dict) -> None:
    """Extract bodies concurrently. Failures are per-article and non-fatal."""
    items = list(articles)
    if not items:
        return
    workers = max(1, min(int(extract_cfg.get("max_workers", 5)), len(items)))

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="extract") as pool:
        futures = {pool.submit(enrich_article, article, extract_cfg): article for article in items}
        done = 0
        for future in as_completed(futures):
            article = futures[future]
            try:
                future.result()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Extraction task failed for %s: %s", article.link, exc)
                article.content = ""
                article.extraction_failed = True
            done += 1
            logger.info(
                "Extracted bodies %d/%d: %s -> %s",
                done,
                len(items),
                article.link,
                "ok" if has_body(article) else "dropped",
            )


def has_body(article: Article) -> bool:
    return bool(article.content.strip()) and not article.extraction_failed

"""Optional fallback for blocked or paywalled article pages, backed by bpc-fetch.

bpc-fetch ships the Bypass Paywalls Clean site database: per-domain request
strategies (spoofed crawler User-Agents, referer headers, script blocking in a
headless browser, archive fallbacks). FeedOverview only uses it as a second
attempt after the normal request + trafilatura path yields no usable body.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from functools import lru_cache
from typing import Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0

# Each browser fallback launches its own headless Chromium; cap how many run at
# once so concurrent article extractions do not exhaust a small CI runner.
_BROWSER_SLOTS = threading.BoundedSemaphore(2)


def available() -> bool:
    """True when the optional bpc-fetch dependency can be imported."""
    try:
        import bpc_fetch.strategy  # noqa: F401
        import bpc_fetch.sites  # noqa: F401
    except Exception:  # noqa: BLE001 - optional dependency
        return False
    return True


@lru_cache(maxsize=1)
def _sites_map() -> dict:
    from bpc_fetch.sites import get_sites_map

    return get_sites_map()


def find_strategy(url: str):
    """Return the BPC ``SiteStrategy`` for the URL's host, or None when unknown."""
    if not available():
        return None
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        return None

    sites = _sites_map()
    labels = host.split(".")
    for index in range(len(labels) - 1):
        strategy = sites.get(".".join(labels[index:]))
        if strategy is not None:
            return strategy

    from bpc_fetch.sites import domain_from_url

    root = domain_from_url(url)
    return sites.get(root) if root else None


async def _fetch_async(url: str, strategy, timeout: float, use_browser: bool):
    import httpx
    from bpc_fetch.strategy import fetch_with_retries

    # Keep each step short so the primary, googlebot and archive attempts all
    # fit inside the overall timeout instead of the last one eating the budget.
    request_timeout = max(3.0, min(10.0, timeout / 3))
    async with httpx.AsyncClient(follow_redirects=True, timeout=request_timeout) as client:
        return await fetch_with_retries(
            url, strategy, client=client, use_browser=bool(use_browser)
        )


def _run_fetch(url: str, strategy, timeout: float, use_browser: bool):
    """Blocking wrapper around the async bypass chain with an overall timeout."""
    return asyncio.run(
        asyncio.wait_for(
            _fetch_async(url, strategy, timeout, use_browser),
            timeout=timeout,
        )
    )


def fetch_article(url: str, extract_cfg: dict) -> Optional[dict]:
    """Fetch a page through bpc-fetch's bypass chain.

    Returns ``{"html", "text", "status", "strategy"}`` where ``text`` is the
    browser DOM extraction when one was produced, or ``None`` when bpc-fetch is
    unavailable or every strategy failed. Never raises.
    """
    if not available():
        return None

    bpc_cfg = extract_cfg.get("bpc_fetch") or {}
    try:
        timeout = float(bpc_cfg.get("timeout", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    timeout = max(3.0, min(120.0, timeout))

    try:
        strategy = find_strategy(url)
    except Exception as exc:  # noqa: BLE001 - strategy lookup must not break extraction
        logger.debug("bpc-fetch strategy lookup failed for %s: %s", url, exc)
        strategy = None

    use_browser = bool(bpc_cfg.get("use_browser"))
    try:
        if use_browser:
            with _BROWSER_SLOTS:
                html, status, dom_result = _run_fetch(url, strategy, timeout, use_browser)
        else:
            html, status, dom_result = _run_fetch(url, strategy, timeout, use_browser)
    except Exception as exc:  # noqa: BLE001 - fallback must never break extraction
        logger.info("bpc-fetch fallback failed for %s: %s", url, exc)
        return None

    if status != 200 or not html:
        return None

    text = ""
    if isinstance(dom_result, dict):
        text = str(dom_result.get("text") or "")
    return {
        "html": html,
        "text": text,
        "status": status,
        "strategy": strategy.bypass_type() if strategy is not None else "fallback",
    }

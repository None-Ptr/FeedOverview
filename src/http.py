"""Single HTTP entry point: timeouts, retries and browser-like request headers."""

from __future__ import annotations

import logging
import time
from typing import Optional
from urllib.parse import urlsplit

import requests

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ALTERNATE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) "
    "Gecko/20100101 Firefox/128.0"
)
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
UA_RETRY_STATUS = frozenset({401, 403})


def request_headers(url: str, user_agent: str, accept: Optional[str]) -> dict[str, str]:
    headers = {
        "User-Agent": user_agent or DEFAULT_USER_AGENT,
        "Accept": accept or "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Cache-Control": "no-cache",
    }
    parts = urlsplit(url)
    if parts.scheme and parts.netloc:
        headers["Referer"] = f"{parts.scheme}://{parts.netloc}/"
    return headers


def request(
    url: str,
    *,
    timeout: float = 15,
    retries: int = 2,
    user_agent: str = DEFAULT_USER_AGENT,
    accept: Optional[str] = None,
) -> tuple[Optional[requests.Response], Optional[str]]:
    """GET a URL and return ``(response, error)``; never raises.

    A 401/403 gets one retry with an alternate browser User-Agent before giving up.
    """
    primary = user_agent or DEFAULT_USER_AGENT
    alternate = ALTERNATE_USER_AGENT if primary != ALTERNATE_USER_AGENT else DEFAULT_USER_AGENT
    headers = request_headers(url, primary, accept)
    retries = max(0, int(retries))
    last_error: object = None
    attempt = 0
    switched_ua = False

    while attempt <= retries:
        try:
            response = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True)
        except requests.RequestException as exc:
            last_error = exc
            logger.warning("Request failed (attempt %d/%d) %s: %s", attempt + 1, retries + 1, url, exc)
        else:
            status = response.status_code
            if status in UA_RETRY_STATUS and not switched_ua:
                switched_ua = True
                headers["User-Agent"] = alternate
                logger.info("HTTP %s for %s; retrying with alternate User-Agent", status, url)
                continue
            if status in RETRYABLE_STATUS:
                last_error = f"HTTP {status}"
                logger.warning("HTTP %s (attempt %d/%d) %s", status, attempt + 1, retries + 1, url)
            elif status >= 400:
                logger.warning("HTTP %s, giving up on %s", status, url)
                return None, f"HTTP {status}"
            else:
                return response, None

        attempt += 1
        if attempt <= retries:
            time.sleep(min(2 ** (attempt - 1), 5))

    logger.warning("Request permanently failed: %s (%s)", url, last_error)
    if last_error is None:
        return None, "unknown error"
    if isinstance(last_error, str):
        return None, last_error
    return None, type(last_error).__name__


def get(
    url: str,
    *,
    timeout: float = 15,
    retries: int = 2,
    user_agent: str = DEFAULT_USER_AGENT,
    accept: Optional[str] = None,
) -> Optional[requests.Response]:
    """GET a URL. Returns the response, or None on permanent failure. Never raises."""
    response, _error = request(
        url,
        timeout=timeout,
        retries=retries,
        user_agent=user_agent,
        accept=accept,
    )
    return response

"""Report which configured feeds and sample article pages are reachable.

Run this from a GitHub Actions runner to test the real deployment network:

    python tools/check_feeds.py

It never fails the build unless ``--strict`` is passed; the point is the
report, not a pass/fail gate.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import feedparser

# Allow `python tools/check_feeds.py` from the repository root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import load_config  # noqa: E402
from src.content import HTML_ACCEPT, extract_text, is_consent_shell  # noqa: E402
from src.http import request as http_request  # noqa: E402

ACCEPT = (
    "application/rss+xml, application/atom+xml, application/xml;q=0.9, "
    "text/xml;q=0.9, */*;q=0.8"
)
REPORT_PATH = "feed-check.md"


@dataclass
class Result:
    category: str
    label: str
    name: str
    url: str
    status: Optional[int] = None
    entries: int = 0
    final_url: str = ""
    error: str = ""
    probed: int = 0
    article_ok: int = 0
    article_failures: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.entries > 0

    @property
    def articles_ok(self) -> bool:
        return self.probed == 0 or self.article_ok == self.probed

    @property
    def article_summary(self) -> str:
        if self.probed == 0:
            return "—"
        return f"{self.article_ok}/{self.probed}"


def _entry_link(entry: dict) -> str:
    link = str(entry.get("link") or "").strip()
    if link:
        return link
    for candidate in entry.get("links") or []:
        if isinstance(candidate, dict) and candidate.get("href"):
            if candidate.get("rel", "alternate") == "alternate":
                return str(candidate["href"]).strip()
    return ""


def _probe_article(link: str, extract_cfg: dict, timeout: float, retries: int) -> tuple[bool, str]:
    response, error = http_request(
        link,
        timeout=timeout,
        retries=retries,
        user_agent=str(extract_cfg.get("user_agent") or ""),
        accept=HTML_ACCEPT,
    )
    if response is None:
        return False, error or "unreachable"
    if not response.encoding:
        response.encoding = response.apparent_encoding
    text = extract_text(response.text, link, extract_cfg)
    min_chars = int(extract_cfg.get("min_content_chars", 80))
    if not text or len(text.strip()) < min_chars:
        return False, "no extractable body"
    if is_consent_shell(text):
        return False, "consent/embed shell"
    return True, "ok"


def check_feed(
    feed: dict,
    extract_cfg: dict,
    timeout: float,
    retries: int,
    articles: int = 0,
) -> Result:
    result = Result(
        category=str(feed.get("category") or ""),
        label=str(feed.get("category_label") or feed.get("category") or ""),
        name=str(feed.get("name") or feed.get("url") or "unknown"),
        url=str(feed.get("url") or ""),
    )
    response, error = http_request(
        result.url,
        timeout=timeout,
        retries=retries,
        user_agent=str(extract_cfg.get("user_agent") or ""),
        accept=ACCEPT,
    )
    if response is None:
        result.error = error or "unreachable"
        return result

    result.status = response.status_code
    result.final_url = response.url
    parsed = feedparser.parse(response.content)
    entries = list(getattr(parsed, "entries", []) or [])
    result.entries = len(entries)
    if not entries:
        result.error = f"no entries (bozo={getattr(parsed, 'bozo', None)})"
        return result

    if articles > 0:
        base = result.final_url or result.url
        links: list[str] = []
        for entry in entries:
            link = _entry_link(entry)
            if link:
                links.append(urljoin(base, link))
            if len(links) >= articles:
                break
        result.probed = len(links)
        for link in links:
            ok, note = _probe_article(link, extract_cfg, timeout, retries)
            if ok:
                result.article_ok += 1
            else:
                result.article_failures.append((link, note))
    return result


def build_report(results: list[Result], config_path: str) -> str:
    ok = [row for row in results if row.ok]
    failed = [row for row in results if not row.ok]
    probed = sum(row.probed for row in results)
    article_ok = sum(row.article_ok for row in results)
    article_failed = probed - article_ok
    runner = "GitHub Actions" if os.environ.get("GITHUB_ACTIONS") == "true" else "local machine"
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    lines = [
        "# Feed reachability report",
        "",
        f"- Generated: {generated}",
        f"- Network: {runner}",
        f"- Config: `{config_path}`",
        f"- Feeds: {len(results)} · reachable: {len(ok)} · failed: {len(failed)}",
    ]
    if probed:
        lines.append(
            f"- Article probes: {probed} · extractable: {article_ok} · failed: {article_failed}"
        )
    lines.append("")

    if failed:
        lines += [
            "## Failed feeds",
            "",
            "| Category | Feed | HTTP | Note | URL |",
            "| --- | --- | --- | --- | --- |",
        ]
        for row in sorted(failed, key=lambda item: (item.category, item.name)):
            status = str(row.status) if row.status is not None else "—"
            lines.append(
                f"| {row.category} | {row.name} | {status} | {row.error or '—'} | {row.url} |"
            )
        lines.append("")
    else:
        lines += ["All configured feeds returned at least one entry.", ""]

    article_failures = [
        (row, link, note)
        for row in results
        for link, note in row.article_failures
    ]
    if article_failures:
        lines += [
            "## Article probe failures",
            "",
            "| Category | Feed | Note | Article URL |",
            "| --- | --- | --- | --- |",
        ]
        for row, link, note in sorted(
            article_failures, key=lambda item: (item[0].category, item[0].name, item[1])
        ):
            lines.append(f"| {row.category} | {row.name} | {note} | {link} |")
        lines.append("")

    lines += [
        "<details>",
        f"<summary>All feeds ({len(results)})</summary>",
        "",
        "| Category | Feed | Entries | Articles | HTTP | Note |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in sorted(results, key=lambda item: (item.category, item.name)):
        status = str(row.status) if row.status is not None else "—"
        note = "ok" if row.ok else (row.error or "failed")
        lines.append(
            f"| {row.category} | {row.name} | {row.entries} | "
            f"{row.article_summary} | {status} | {note} |"
        )
    lines += ["", "</details>", ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check RSS feed and sample article reachability from this network."
    )
    parser.add_argument("--config", default=os.environ.get("FEED_CONFIG", "config.yaml"))
    parser.add_argument("--timeout", type=float, default=15.0, help="Seconds per request")
    parser.add_argument("--retries", type=int, default=1, help="Retries after the first attempt")
    parser.add_argument("--workers", type=int, default=16, help="Concurrent requests")
    parser.add_argument(
        "--articles",
        type=int,
        default=1,
        help="Article pages to probe per feed (0 disables article probes)",
    )
    parser.add_argument("--report", default=REPORT_PATH, help="Markdown report path")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 when any feed or probed article fails",
    )
    args = parser.parse_args(argv)
    articles = max(0, int(args.articles))

    cfg = load_config(args.config)
    feeds = cfg.get("feeds") or []
    extract_cfg = cfg.get("extract") or {}

    started = time.time()
    total = len(feeds)
    results: list[Result] = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(
                check_feed, feed, extract_cfg, args.timeout, args.retries, articles
            ): feed
            for feed in feeds
        }
        for future in as_completed(futures):
            feed = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001 - keep probing other feeds
                result = Result(
                    category=str(feed.get("category") or ""),
                    label=str(feed.get("category_label") or feed.get("category") or ""),
                    name=str(feed.get("name") or feed.get("url") or "unknown"),
                    url=str(feed.get("url") or ""),
                    error=f"{type(exc).__name__}: {exc}",
                )
            results.append(result)
            done = len(results)
            status = "OK  " if result.ok and result.articles_ok else "FAIL"
            detail = (
                f"entries={result.entries}, articles={result.article_summary}"
                if result.ok
                else f"error={result.error or 'failed'}"
            )
            print(
                f"[{done}/{total}] {status} {result.category:11} {result.name} ({detail})",
                flush=True,
            )

    report = build_report(results, args.config)
    Path(args.report).write_text(report, encoding="utf-8")
    print(report)

    failed = sum(1 for row in results if not row.ok)
    article_probed = sum(row.probed for row in results)
    article_failed = sum(row.probed - row.article_ok for row in results)
    summary = (
        f"Feed check: {len(results) - failed}/{len(results)} reachable; "
        f"articles: {article_probed - article_failed}/{article_probed} extractable "
        f"in {time.time() - started:.1f}s"
    )
    print(summary)
    problems = failed + article_failed
    print(
        f"::warning::{problems} check(s) failed; see {args.report}"
        if problems
        else f"::notice::{summary}"
    )

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as handle:
            handle.write(report + "\n")

    if args.strict and (failed or (articles > 0 and article_failed)):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

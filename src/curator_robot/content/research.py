"""Authoritative source fetcher for grounding learning notes and preventing URL hallucination."""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# Allowed authoritative domains for evergreen security research
TRUSTED_DOMAINS = (
    "owasp.org",
    "cheatsheetseries.owasp.org",
    "developer.mozilla.org",
    "datatracker.ietf.org",
    "rfc-editor.org",
    "nvd.nist.gov",
    "cwe.mitre.org",
    "twcert.org.tw",
    "www.twcert.org.tw",
    "portswigger.net",
)


@dataclass(slots=True)
class FetchedSource:
    """Verified authoritative reference with extracted plain-text excerpt."""

    title: str
    url: str
    excerpt: str
    fetched_live: bool


class ResearchFetcher:
    """Fetches and extracts readable excerpts from authoritative security references."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 10.0,
        max_chars_per_source: int = 2400,
        trusted_domains: tuple[str, ...] | list[str] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._timeout = timeout_seconds
        self._max_chars = max_chars_per_source
        self._trusted_domains: tuple[str, ...] = (
            TRUSTED_DOMAINS if trusted_domains is None else tuple(d.lower() for d in trusted_domains)
        )
        self._http_client = http_client

    def is_trusted_url(self, url: str) -> bool:
        try:
            parsed = httpx.URL(url)
            scheme = (parsed.scheme or "").lower()
            host = (parsed.host or "").lower()
        except Exception:
            return False
        if scheme not in {"http", "https"} or not host:
            return False
        if not self._trusted_domains:
            return True
        return any(host == domain or host.endswith(f".{domain}") for domain in self._trusted_domains)

    @staticmethod
    def _extract_readable_text(html: str, max_chars: int) -> str:
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "aside", "noscript"]):
            tag.decompose()
        container = soup.find("main") or soup.find("article") or soup.body or soup
        text = " ".join(container.get_text(separator=" ", strip=True).split())
        if len(text) > max_chars:
            return text[:max_chars].rsplit(" ", 1)[0] + "..."
        return text

    async def fetch_sources(self, authoritative_urls: list[dict[str, str]]) -> list[FetchedSource]:
        """Fetch each trusted source URL; degrade gracefully if offline/timeout."""
        results: list[FetchedSource] = []
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(
            timeout=self._timeout,
            follow_redirects=True,
            headers={"User-Agent": "CuratorRobot-SecurityStudyNotes/0.1 (Educational)"},
        )
        try:
            for entry in authoritative_urls:
                title = entry.get("title", "").strip() or entry.get("url", "")
                url = entry.get("url", "").strip()
                if not url or not self.is_trusted_url(url):
                    logger.warning("Skipping untrusted or empty reference URL: %s", url)
                    continue
                try:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    excerpt = self._extract_readable_text(resp.text, self._max_chars)
                    results.append(
                        FetchedSource(title=title, url=url, excerpt=excerpt, fetched_live=True)
                    )
                except Exception as exc:
                    logger.warning("Could not fetch %s live (%s); using URL metadata only.", url, exc)
                    results.append(
                        FetchedSource(
                            title=title,
                            url=url,
                            excerpt="(無法即時抓取全文，請依此權威文件之既有標準規範撰寫，勿捏造細節。)",
                            fetched_live=False,
                        )
                    )
        finally:
            if owns_client:
                await client.aclose()

        return results

    @staticmethod
    def format_for_prompt(sources: list[FetchedSource]) -> str:
        if not sources:
            return "(無額外參考連結)"
        blocks: list[str] = []
        for idx, src in enumerate(sources, start=1):
            blocks.append(
                f"[{idx}] {src.title}\n"
                f"URL: {src.url}\n"
                f"重點摘錄：{src.excerpt}"
            )
        return "\n\n".join(blocks)

"""RSS 2.0 / Atom news fetcher with keyword relevance scoring and DB guid deduplication."""

from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from curator_robot.db.models import NewsItem, Post

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ParsedFeedEntry:
    """Normalized RSS/Atom feed item."""

    source_name: str
    guid: str
    title: str
    url: str
    summary: str
    published_at: datetime | None


def _strip_html(raw: str, max_chars: int = 4000) -> str:
    if not raw:
        return ""
    text = " ".join(BeautifulSoup(raw, "html.parser").get_text(separator=" ", strip=True).split())
    if len(text) > max_chars:
        return text[:max_chars].rsplit(" ", 1)[0] + "..."
    return text


def _parse_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    cleaned = raw.strip()
    try:
        dt = parsedate_to_datetime(cleaned)
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    except Exception:
        return None


def parse_feed_xml(xml_text: str, *, source_name: str) -> list[ParsedFeedEntry]:
    """Parse both RSS 2.0 (<item>) and Atom (<entry>) feeds using standard library XML."""
    entries: list[ParsedFeedEntry] = []
    root = ET.fromstring(xml_text)

    # RSS 2.0 items
    rss_items = root.findall(".//item")
    if rss_items:
        for item in rss_items:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            guid = (item.findtext("guid") or link or title).strip()
            desc_raw = item.findtext("description") or ""
            encoded_raw = (
                item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or ""
            )
            body_raw = encoded_raw if len(encoded_raw) > len(desc_raw) else desc_raw
            pub_raw = item.findtext("pubDate") or item.findtext("{http://purl.org/dc/elements/1.1/}date")
            if not title or not link:
                continue
            entries.append(
                ParsedFeedEntry(
                    source_name=source_name,
                    guid=guid[:255],
                    title=title[:300],
                    url=link[:500],
                    summary=_strip_html(body_raw),
                    published_at=_parse_datetime(pub_raw),
                )
            )
        return entries

    # Atom entries
    atom_ns = "{http://www.w3.org/2005/Atom}"
    for entry in root.findall(f".//{atom_ns}entry"):
        title = (entry.findtext(f"{atom_ns}title") or "").strip()
        link = ""
        for link_el in entry.findall(f"{atom_ns}link"):
            href = (link_el.attrib.get("href") or "").strip()
            rel = link_el.attrib.get("rel", "alternate")
            if href and rel == "alternate":
                link = href
                break
            if href and not link:
                link = href
        guid = (entry.findtext(f"{atom_ns}id") or link or title).strip()
        summary_raw = entry.findtext(f"{atom_ns}summary") or ""
        content_raw = entry.findtext(f"{atom_ns}content") or ""
        body_raw = content_raw if len(content_raw) > len(summary_raw) else summary_raw
        pub_raw = entry.findtext(f"{atom_ns}updated") or entry.findtext(f"{atom_ns}published")
        if not title or not link:
            continue
        entries.append(
            ParsedFeedEntry(
                source_name=source_name,
                guid=guid[:255],
                title=title[:300],
                url=link[:500],
                summary=_strip_html(body_raw),
                published_at=_parse_datetime(pub_raw),
            )
        )
    return entries


def parse_cisa_kev_json(json_text: str, *, source_name: str, limit: int = 15) -> list[ParsedFeedEntry]:
    """Parse CISA Known Exploited Vulnerabilities JSON and link each CVE to official cve.org."""
    payload = json.loads(json_text)
    vulns = payload.get("vulnerabilities", [])
    if not isinstance(vulns, list):
        return []

    sorted_vulns = sorted(
        vulns,
        key=lambda v: str(v.get("dateAdded", "")),
        reverse=True,
    )[:limit]

    entries: list[ParsedFeedEntry] = []
    for item in sorted_vulns:
        cve_id = str(item.get("cveID", "")).strip()
        if not cve_id:
            continue
        vendor = str(item.get("vendorProject", "")).strip()
        product = str(item.get("product", "")).strip()
        vuln_name = str(item.get("vulnerabilityName", "")).strip()
        short_desc = str(item.get("shortDescription", "")).strip()
        required_action = str(item.get("requiredAction", "")).strip()
        date_added = str(item.get("dateAdded", "")).strip()

        label = " ".join(part for part in (vendor, product) if part)
        title = f"{cve_id} ({label}): {vuln_name}" if label else f"{cve_id}: {vuln_name}"
        summary_parts = [part for part in (short_desc, f"Required action: {required_action}" if required_action else "") if part]
        entries.append(
            ParsedFeedEntry(
                source_name=source_name,
                guid=f"cve:{cve_id}",
                title=title[:300],
                url=f"https://www.cve.org/CVERecord?id={cve_id}",
                summary=" ".join(summary_parts)[:1200],
                published_at=_parse_datetime(date_added),
            )
        )
    return entries


CVE_ID_PATTERN = re.compile(r"\bCVE-\d{4}-\d{4,7}\b", re.IGNORECASE)

# Signals indicating a "Critical / Very Severe" (非常嚴重) security event
CRITICAL_SEVERITY_PATTERN = re.compile(
    r"(?:"
    r"\bcritical\b|\bzero[- ]day\b|\b0[- ]day\b|\bactively\s+exploited\b|\bin\s+the\s+wild\b"
    r"|\bremote\s+code\s+execution\b|\bRCE\b|\bpre[- ]auth\b|\bunauthenticated\b"
    r"|\bCVSS(?:\s*v?\d(?:\.\d)?)?[:\s]+(?:9\.\d|10(?:\.0)?)\b"
    r"|\bsupply[- ]chain\b|\bransomware\b|\bmass\s+exploitation\b"
    r"|零日|重大漏洞|嚴重漏洞|高危漏洞|緊急修補|正遭(?:積極)?利用|遭野外利用|遠端程式碼執行|大規模外洩|供應鏈攻擊|勒索軟體"
    r")",
    re.IGNORECASE,
)


def extract_cve_ids(text: str) -> set[str]:
    """Extract normalized uppercase CVE IDs from title/summary."""
    return {m.upper() for m in CVE_ID_PATTERN.findall(text or "")}


def score_relevance(
    title: str,
    summary: str,
    keywords: list[str],
    *,
    is_kev_source: bool = False,
) -> int:
    """Compute a 0-100 priority score where >=85 indicates Critical (非常嚴重)."""
    haystack = f"{title} {summary}"
    haystack_lower = haystack.lower()
    title_lower = title.lower()

    score = 0
    if is_kev_source:
        # CISA KEV = confirmed actively exploited in the wild -> Critical tier
        score += 85

    critical_hits = len(CRITICAL_SEVERITY_PATTERN.findall(haystack))
    if critical_hits >= 2:
        score += 90
    elif critical_hits == 1:
        score += 65

    if keywords:
        for kw in keywords:
            token = kw.strip().lower()
            if not token:
                continue
            if token in title_lower:
                score += 20
            elif token in haystack_lower:
                score += 8
    elif score == 0:
        score = 50

    return min(score, 100)


CVE_VENDOR_PAREN_PATTERN = re.compile(r"CVE-\d{4}-\d{4,7}\s*\(([^)]+)\)", re.IGNORECASE)
TITLE_ASCII_WORD_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9._-]{2,}")
VENDOR_STOPWORDS = frozenset(
    {
        "the",
        "how",
        "why",
        "new",
        "cve",
        "cisa",
        "critical",
        "high",
        "zero",
        "day",
        "security",
        "update",
        "updates",
        "vulnerability",
        "flaw",
        "flaws",
        "attack",
        "attackers",
        "patch",
        "patches",
        "report",
        "building",
        "protecting",
        "bringing",
        "ahead",
        "open",
        "using",
        "with",
        "for",
        "from",
        "and",
        "are",
        "you",
        "can",
        "web",
        "api",
    }
)


def extract_vendor_key(title: str) -> str | None:
    """Extract normalized vendor/product key from a news title to avoid back-to-back same-vendor posts."""
    if not title:
        return None
    paren_match = CVE_VENDOR_PAREN_PATTERN.search(title)
    if paren_match:
        tokens = [
            tok.lower()
            for tok in TITLE_ASCII_WORD_PATTERN.findall(paren_match.group(1))
            if tok.lower() not in VENDOR_STOPWORDS
        ]
        if tokens:
            return tokens[0]
    for tok in TITLE_ASCII_WORD_PATTERN.findall(title):
        lower = tok.lower()
        if lower not in VENDOR_STOPWORDS and not lower.startswith("cve-"):
            return lower
    return None


class RSSFetcher:
    """Fetches profile-configured RSS/Atom feeds and persists deduplicated NewsItems."""

    def __init__(
        self,
        *,
        feeds: list[dict[str, str]],
        keywords: list[str] | None = None,
        timeout_seconds: float = 12.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._feeds = feeds
        self._keywords = keywords or []
        self._timeout = timeout_seconds
        self._http_client = http_client
        # Keep brief summaries in memory keyed by guid for immediate drafting
        self._summary_cache: dict[str, str] = {}

    def get_cached_summary(self, guid: str) -> str:
        return self._summary_cache.get(guid, "")

    async def sync_feeds(self, session: Session, *, max_per_feed: int = 15) -> int:
        """Fetch all configured RSS feeds and insert unseen entries into news_items."""
        if not self._feeds:
            return 0

        existing_guids = set(session.scalars(select(NewsItem.guid)).all())
        inserted = 0

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(
            timeout=self._timeout,
            follow_redirects=True,
            headers={"User-Agent": "CuratorRobot-NewsCurator/0.1 (RSS Reader)"},
        )
        try:
            for feed in self._feeds:
                source_name = feed.get("name", "").strip() or feed.get("url", "RSS")
                url = feed.get("url", "").strip()
                feed_format = feed.get("format", "rss").strip().lower()
                if not url:
                    continue
                try:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    if feed_format == "cisa_kev_json":
                        parsed_entries = parse_cisa_kev_json(
                            resp.text, source_name=source_name, limit=max_per_feed
                        )
                    else:
                        parsed_entries = parse_feed_xml(resp.text, source_name=source_name)[:max_per_feed]
                except Exception as exc:
                    logger.warning("Failed to fetch feed %s (%s): %s", source_name, url, exc)
                    continue

                for entry in parsed_entries:
                    self._summary_cache[entry.guid] = entry.summary
                    if entry.guid in existing_guids:
                        continue
                    rel_score = score_relevance(
                        entry.title,
                        entry.summary,
                        self._keywords,
                        is_kev_source=(feed_format == "cisa_kev_json"),
                    )
                    session.add(
                        NewsItem(
                            source_name=entry.source_name,
                            guid=entry.guid,
                            title=entry.title,
                            url=entry.url,
                            published_at=entry.published_at,
                            relevance_score=rel_score,
                            status="NEW",
                        )
                    )
                    existing_guids.add(entry.guid)
                    inserted += 1
        finally:
            if owns_client:
                await client.aclose()

        if inserted > 0:
            session.commit()
        return inserted

    @staticmethod
    def select_top_news_item(
        session: Session,
        *,
        min_score: int = 15,
        now_utc: datetime | None = None,
        fresh_window_days: int = 14,
    ) -> NewsItem | None:
        """Select the best unseen NewsItem strictly ordered by:
        1. Critical severity (非常嚴重, score >= 85) within fresh window
        2. Newest publication timestamp (盡量最新)
        3. Never-shared before (unseen status + skipping CVE IDs already covered in USED items)
        """
        candidates = list(
            session.scalars(
                select(NewsItem)
                .where(NewsItem.status == "NEW", NewsItem.relevance_score >= min_score)
                .order_by(desc(NewsItem.published_at), desc(NewsItem.relevance_score), desc(NewsItem.id))
            ).all()
        )
        if not candidates:
            return None

        # Collect CVE IDs already covered in previously USED news items so we never re-report the same CVE
        used_items = list(session.scalars(select(NewsItem).where(NewsItem.status == "USED")).all())
        covered_cves: set[str] = set()
        for used in used_items:
            covered_cves.update(extract_cve_ids(f"{used.guid} {used.title} {used.url}"))

        now = now_utc or datetime.now(UTC)
        fresh_cutoff = now - timedelta(days=fresh_window_days)
        recent_24h_cutoff = now - timedelta(hours=24)

        # Collect vendors/products already drafted in the last 24h so a daily batch diversifies topics
        recent_post_news_ids = set(
            session.scalars(
                select(Post.news_item_id).where(
                    Post.news_item_id.is_not(None),
                    Post.created_at >= recent_24h_cutoff,
                )
            ).all()
        )
        recent_vendors: set[str] = set()
        for used in used_items:
            if used.id in recent_post_news_ids:
                vk = extract_vendor_key(used.title)
                if vk:
                    recent_vendors.add(vk)

        def _rank_key(item: NewsItem) -> tuple[int, int, int, int, float, int]:
            item_cves = extract_cve_ids(f"{item.guid} {item.title} {item.url}")
            is_unseen_cve = 0 if (item_cves and item_cves.issubset(covered_cves)) else 1
            item_vendor = extract_vendor_key(item.title)
            is_diverse_vendor = 0 if (item_vendor and item_vendor in recent_vendors) else 1

            pub = item.published_at
            if pub is not None and pub.tzinfo is None:
                pub = pub.replace(tzinfo=UTC)
            is_fresh = 1 if (pub is None or pub >= fresh_cutoff) else 0

            # Severity tier: 2 = Critical (非常嚴重 >=85), 1 = High (>=50), 0 = Normal
            if item.relevance_score >= 85:
                severity_tier = 2
            elif item.relevance_score >= 50:
                severity_tier = 1
            else:
                severity_tier = 0

            pub_ts = pub.timestamp() if pub is not None else 0.0
            # Priority order:
            # 1) Never covered same CVE before
            # 2) Diverse vendor/product (not already drafted in last 24h)
            # 3) Fresh Critical (is_fresh & severity_tier==2) outranks everything
            # 4) Severity tier (非常嚴重 > 高相關 > 一般)
            # 5) Newest published_at timestamp (盡量挑最新)
            # 6) Raw relevance_score tiebreaker
            return (
                is_unseen_cve,
                is_diverse_vendor,
                1 if (is_fresh and severity_tier == 2) else 0,
                severity_tier if is_fresh else max(severity_tier - 1, 0),
                pub_ts,
                item.relevance_score,
            )

        best = max(candidates, key=_rank_key)
        # If every remaining candidate was an already-covered duplicate CVE, still return None?
        # Keep fallback only if non-duplicate exists; otherwise skip duplicate CVEs cleanly.
        best_cves = extract_cve_ids(f"{best.guid} {best.title} {best.url}")
        if best_cves and best_cves.issubset(covered_cves):
            return None
        return best

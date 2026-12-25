"""Security ethics red-line and style compliance checks (PRD Sections 2 & 4)."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field


class ComplianceViolationError(RuntimeError):
    """Raised when generated content violates hard security/legal/de-identification red lines."""

    def __init__(self, violations: list[str]) -> None:
        self.violations = violations
        super().__init__("Compliance red-line violation: " + "; ".join(violations))


# Hard-block patterns specific to cybersecurity educational profiles (no exploit/attack payloads)
EXPLOIT_REDLINE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("SQL exploit payload", re.compile(r"\bUNION\s+(?:ALL\s+)?SELECT\b", re.IGNORECASE)),
    ("Destructive SQL payload", re.compile(r";\s*DROP\s+TABLE\b", re.IGNORECASE)),
    (
        "Executable XSS alert payload",
        re.compile(r"<script[^>]*>[^<]*alert\s*\(", re.IGNORECASE),
    ),
    ("Automated exploit CLI command", re.compile(r"\b(?:sqlmap|msfconsole|hydra)\s+-", re.IGNORECASE)),
    (
        "Reverse shell / piped remote execution",
        re.compile(
            r"(?:\bnc\s+-e\s+/bin/|\bbash\s+-i\s+>&|curl\s+[^|\n]+\|\s*(?:ba)?sh\b)", re.IGNORECASE
        ),
    ),
)

# Universal hard-block credential leak patterns (always enforced across every profile)
CREDENTIAL_REDLINE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Leaked API key / cloud credential",
        re.compile(
            r"\b(?:sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,}|AQ\.[0-9A-Za-z._-]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b"
        ),
    ),
)

HARD_REDLINE_PATTERNS = EXPLOIT_REDLINE_PATTERNS + CREDENTIAL_REDLINE_PATTERNS

# Soft-warning AI clichés, rigid transitional filler, and banned marketing terms
BANNED_STYLE_PHRASES: tuple[str, ...] = (
    "總而言之",
    "這不僅是",
    "希望對你有幫助",
    "值得我們深思",
    "讓我們一起來看看",
    "乾貨",
    "必看",
    "行動呼籲",
    "收藏起來",
    "嚇出一身冷汗",
    "才驚覺",
    "貪圖方便",
    "萬事大吉",
    "門戶大開",
    "萬萬不能",
    "標準的做法應該是",
    "才是正解",
    "簡直把",
    "聽取所有網卡",
    "中間人看光光",
    "風險邊界",
    "現在比較主流的做法",
    "直到後來",
    "整碗端走",
    "整碗被端走",
    "交由",
    "乖乖",
    "看光",
    "深刻體會到",
    "代碼",
    "服務器",
    "數據庫",
    "內存",
    "默認",
    "分分鐘",
    "帶你看懂",
    "枚舉",
    "補丁",
    "才算完整",
    "才是完整收尾",
)

IPV4_PATTERN = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")

# RFC 5737 documentation ranges + RFC 1918 private + loopback/unspecified allowed in examples
ALLOWED_IP_NETWORKS = (
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("0.0.0.0/8"),
)


@dataclass(slots=True)
class ComplianceReport:
    """Result of evaluating generated text against hard red lines and style rules."""

    hard_violations: list[str] = field(default_factory=list)
    style_warnings: list[str] = field(default_factory=list)

    @property
    def passed_hard_checks(self) -> bool:
        return len(self.hard_violations) == 0


def _find_non_placeholder_public_ips(text: str) -> list[str]:
    flagged: list[str] = []
    for match in IPV4_PATTERN.finditer(text):
        candidate = match.group(1)
        try:
            addr = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if not any(addr in net for net in ALLOWED_IP_NETWORKS):
            flagged.append(candidate)
    return flagged


def check_compliance(
    texts: list[str],
    *,
    enable_exploit_guard: bool = True,
    banned_style_phrases: tuple[str, ...] | list[str] = BANNED_STYLE_PHRASES,
) -> ComplianceReport:
    """Inspect generated texts for security red lines, de-identification, and banned AI clichés."""
    report = ComplianceReport()
    combined = "\n".join(texts)

    active_patterns = (
        EXPLOIT_REDLINE_PATTERNS + CREDENTIAL_REDLINE_PATTERNS
        if enable_exploit_guard
        else CREDENTIAL_REDLINE_PATTERNS
    )
    for label, pattern in active_patterns:
        if pattern.search(combined):
            report.hard_violations.append(f"偵測到禁用規則：{label}")

    public_ips = _find_non_placeholder_public_ips(combined)
    if public_ips:
        report.hard_violations.append(
            f"偵測到未去識別化的公開 IP：{', '.join(public_ips)}（請改用 192.0.2.1 等保留位址）"
        )

    for phrase in banned_style_phrases:
        if phrase and phrase in combined:
            report.style_warnings.append(f"包含禁用 AI/行銷慣用語：「{phrase}」")

    return report

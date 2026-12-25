"""Mainline content generation engine with long-term memory, source grounding, and fact-checking."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import textwrap
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from curator_robot.config import Settings
from curator_robot.content.compliance import ComplianceViolationError, check_compliance
from curator_robot.content.prompt_loader import PromptLoader
from curator_robot.content.research import FetchedSource, ResearchFetcher
from curator_robot.content.rss_fetcher import RSSFetcher
from curator_robot.db.models import (
    CurriculumTopic,
    NewsItem,
    Post,
    PostFormat,
    PostSegment,
    PostStatus,
    PostTrack,
    RateLimitAction,
    SegmentStatus,
    TopicStatus,
)
from curator_robot.llm.base import LLMProvider
from curator_robot.llm.schemas import DraftGenerationOutput, TechnicalFactCheckOutput
from curator_robot.profile import BotProfile
from curator_robot.threads.rate_limiter import RateLimiter, RateLimitExceededError

logger = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class WritingStyle:
    """Randomized natural post style to prevent repetitive AI 4-part formulas."""

    name: str
    weight: float
    instructions: str
    ending_rule: str


WRITING_STYLES: tuple[WritingStyle, ...] = (
    WritingStyle(
        name="one_breath_memo",
        weight=0.30,
        instructions=(
            "【極短隨手筆記（約 140～220 字，只寫 1～2 段不等長，不附程式碼，不編號）】"
            "像剛查完文件或踩完雷隨手在 Threads 打一段筆記：全篇用自然台灣口語（跟／把，絕不用與／將），"
            "只講透 1 個真實容易誤判的技術機制或實務例外，可自然加一句簡短括號補充。"
        ),
        ending_rule="自然句點停筆，不硬湊總結段，嚴禁結尾反問。",
    ),
    WritingStyle(
        name="edge_case_note",
        weight=0.25,
        instructions=(
            "【反直覺實務細節（約 160～250 字，2 段不等長，不編號不套簡報標頭）】"
            "不從頭背定義，直接切入 1 個照著基本做法做完還是會出事的真實原因（例如哪個預設值、哪層權限沒鎖到），"
            "語氣平實像工程師在團隊 Slack 順手提醒，絕不寫「很多人習慣」「正統做法是」「有個很常見的雷點」。"
        ),
        ending_rule="收在具體可驗證的檢查動作或防護設定，嚴禁結尾問句。",
    ),
    WritingStyle(
        name="code_review_catch",
        weight=0.20,
        instructions=(
            "【Code Review 觀察（約 170～260 字，2 段不等長）】"
            "從 review 程式碼或設定檔看到的單一具體寫法切入（只鎖定同一個技術對象，不跨題硬塞不相干的 buzzword），"
            "清楚講出正確修法跟安全工具的真實運作原理（絕不誤述工具機制）。"
        ),
        ending_rule="補上明確修法就停筆，嚴禁結尾反問。",
    ),
    WritingStyle(
        name="snippet_opener",
        weight=0.15,
        instructions=(
            "【短程式碼／指令開場（約 170～260 字，2 段不等長）】"
            "開頭只放 1～3 行 100% 確定能執行的真實 code 或 CLI 指令（2 格縮排、純文字無反引號），"
            "**務必先在腦中演練指令結果與正文說法 100% 一致**（例如 `git rm` 是新增 commit，不是洗歷史！洗歷史是 `git reset --hard HEAD~1` + `git push --force`），"
            "後面用兩短段講透為何無效與真正解法（不重複標題句子）。"
        ),
        ending_rule="收在與同一段指令直接相關的實務防護，嚴禁結尾反問。",
    ),
    WritingStyle(
        name="short_checklist",
        weight=0.10,
        instructions=(
            "【無標頭短行筆記（約 160～240 字）】"
            "第一句口語破題後，直接用 2～3 行短句換行陳述（不要寫 `1. XXX：` 這種簡報公文小標！直接用 `- ` 或自然短句換行），"
            "每一點只談同一主題的實務細節，絕不把無關東西硬塞進去。"
        ),
        ending_rule="最後一行講完直接收尾，嚴禁結尾反問。",
    ),
)


NEWS_STYLES: tuple[WritingStyle, ...] = (
    WritingStyle(
        name="news_casual_reaction",
        weight=0.40,
        instructions=(
            "【工程師短隨筆反應（約 150～230 字，2 段不等長，完全不編號、不寫簡報小標）】"
            "像台灣工程師滑到這篇技術文章或漏洞公告後，順手跟同行聊兩段重點："
            "第一段直接講清楚產品、CVE／修補版號（若有）跟真正有意思的核心成因＋不受影響條件；"
            "第二段用一句自己的實務視角或現實限制收尾（不照原文順序逐段摘要，絕不用「1. 觸發條件與威脅：」這種公文條列！）。"
        ),
        ending_rule="平實句點收尾，嚴禁 CERT 公告腔「請盡快更新至」或結尾問句。",
    ),
    WritingStyle(
        name="news_two_chunk_take",
        weight=0.35,
        instructions=(
            "【兩段不等長快評（約 160～240 字，嚴格只寫 2 段，無編號無小標）】"
            "第一段長一點（約 100～140 字）：直球交代核心事件、完整觸發前置條件（不可砍半）與誰不受影響；"
            "第二段短一點（約 50～90 字）：直接給出修補版號（含正確 EOL 邊界）或工程師看這架構的實戰考量。"
        ),
        ending_rule="講完升級版號或實戰考量直接收尾，嚴禁結尾反問。",
    ),
    WritingStyle(
        name="news_dev_angle",
        weight=0.25,
        instructions=(
            "【單一技術點放大聊（約 160～240 字，1～2 段＋簡短括號補充，不寫 1/2/3 簡報體）】"
            "敢於捨棄原文次要段落，只挑 1 個工程師最有感的設計或漏洞機制講透，同時嚴守原文主體歸屬與所有關鍵版號／前提，"
            "AI 與資安英文術語保留原文（如 Prompt Injection、Site Isolation），不硬翻成簡中機翻詞。"
        ),
        ending_rule="自然收在工程師自己的現實判斷，嚴禁雙重提醒模板或問句。",
    ),
)


@dataclass(slots=True)
class GeneratedDraftBundle:
    """Persisted Post plus linked source (curriculum topic or news item), warnings, and fact-check."""

    post: Post
    topic: CurriculumTopic | None = None
    news_item: NewsItem | None = None
    style_warnings: list[str] = field(default_factory=list)
    fact_check_summary: str | None = None


class ContentEngine:
    """Generates grounded, persona-aligned security study drafts from the curriculum."""

    def __init__(
        self,
        *,
        settings: Settings,
        llm_provider: LLMProvider,
        prompt_loader: PromptLoader,
        research_fetcher: ResearchFetcher,
        rate_limiter: RateLimiter,
        profile: BotProfile | None = None,
        rss_fetcher: RSSFetcher | None = None,
    ) -> None:
        self._settings = settings
        self._llm = llm_provider
        self._prompts = prompt_loader
        self._research = research_fetcher
        self._rate_limiter = rate_limiter
        self._profile = profile
        self._rss_fetcher = rss_fetcher

    @staticmethod
    def select_next_topic(session: Session, topic_id: int | None = None) -> CurriculumTopic | None:
        if topic_id is not None:
            return session.get(CurriculumTopic, topic_id)
        stmt = (
            select(CurriculumTopic)
            .where(CurriculumTopic.status == TopicStatus.PENDING.value)
            .order_by(CurriculumTopic.day_number.asc())
            .limit(1)
        )
        return session.scalar(stmt)

    @staticmethod
    def get_recent_memories(session: Session, limit: int = 5) -> list[str]:
        stmt = (
            select(Post)
            .where(Post.status == PostStatus.PUBLISHED.value, Post.memory_summary != "")
            .order_by(desc(Post.published_at), desc(Post.id))
            .limit(limit)
        )
        posts = list(session.scalars(stmt).all())
        memories: list[str] = []
        for idx, post in enumerate(posts, start=1):
            date_str = post.published_at.strftime("%Y-%m-%d") if post.published_at else "近期"
            memories.append(f"{idx}. [{date_str}] {post.memory_summary}")
        return memories

    @staticmethod
    def _ground_references(
        llm_output: DraftGenerationOutput,
        fetched_sources: list[FetchedSource],
    ) -> list[dict[str, str]]:
        """Keep only verified URLs from fetched_sources to prevent URL hallucination."""
        allowed_by_url = {src.url: src.title for src in fetched_sources}
        grounded: list[dict[str, str]] = []
        seen: set[str] = set()
        for ref in llm_output.references:
            if ref.url in allowed_by_url and ref.url not in seen:
                grounded.append({"title": ref.title or allowed_by_url[ref.url], "url": ref.url})
                seen.add(ref.url)
        if not grounded:
            grounded = [{"title": src.title, "url": src.url} for src in fetched_sources]
        return grounded

    @staticmethod
    def _strip_markdown(text: str) -> str:
        """Remove Markdown inline backticks and bold markers since Threads renders plain text."""
        cleaned = re.sub(r"`([^`\n]+)`", r"\1", text)
        cleaned = re.sub(r"\*\*([^\*\n]+)\*\*", r"\1", cleaned)
        return cleaned.strip()

    # Conservative, 100%-unambiguous Mainland Chinese -> Taiwan engineer terminology replacements
    # plus exact duplicate-verb cleanup. Never mutates URLs or English identifiers.
    _TW_TERM_REPLACEMENTS: tuple[tuple[str, str], ...] = (
        ("多路複用", "multiplexing"),
        ("高並發", "高併發"),
        ("並發", "併發"),
        ("下沉到", "交給"),
        ("扣減", "扣款"),
        ("應用層", "程式層"),
        ("客戶端", "client "),
        ("重試封包", "重試請求"),
        ("導出", "匯出"),
        ("日誌", "log "),
        ("代碼", "程式碼"),
        ("服務器", "伺服器"),
        ("數據庫", "資料庫"),
        ("內存", "記憶體"),
        ("默認", "預設"),
        ("補丁", "patch "),
        ("更新包", "安全性更新"),
        ("執行時", "runtime "),
        ("目錄穿越", "Path Traversal "),
        ("字串拼接", "串字串"),
        ("利用鏈", "攻擊鏈"),
        ("審計", "稽核"),
        ("連線抖動", "連線不穩"),
        ("網路抖動", "網路不穩"),
        ("維護窗", "維護時段"),
        ("升級 binary", "升級套件"),
        ("預設配置", "預設設定"),
        ("未授權 RCE", "免登入 RCE"),
        ("補償防護", "權宜措施"),
        ("集中式記錄", "集中式 log 平台"),
        ("全域正則", "全域 regex"),
        ("正則", "regex "),
        ("排查", "查"),
        ("間接提示詞注入", "Indirect Prompt Injection "),
        ("提示詞注入", "Prompt Injection "),
        ("提示詞", "prompt "),
        ("不可信的", "不信任的"),
        ("退回給使用者", "交回給使用者"),
        ("級別", "層級"),
        ("查詢政策", "RLS policy "),
        ("拼接內容", "混雜內容"),
        ("藉由", "透過"),
        ("跳轉", "轉址"),
        ("這支漏洞", "這個漏洞"),
        ("複盤", "回顧"),
        ("側錄 Cookie", "偷讀 Cookie"),
        ("第三方腳本", "第三方 script "),
        ("測試腳本", "測試 script "),
        ("亂漂移版號", "讓版號跑掉"),
        ("沙箱", "沙盒"),
        ("輪換換掉", "換掉"),
        ("全部重新換掉", "全部換掉"),
        ("無效雜訊", "雜訊"),
        ("算一次運算", "跑一次運算"),
    )

    @classmethod
    def _normalize_pangu_spacing(cls, text: str) -> str:
        """Ensure consistent single-space separation between CJK and ASCII alphanumerics across hooks & body."""
        # Protect URLs from spacing mutation
        url_placeholders: dict[str, str] = {}

        def _hold_url(match: re.Match[str]) -> str:
            token = f"__URL_HOLD_{len(url_placeholders)}__"
            url_placeholders[token] = match.group(0)
            return token

        protected = re.sub(r"https?://[^\s,，。：；？！）\)]+", _hold_url, text)
        protected = re.sub(r"([\u4e00-\u9fff])([A-Za-z0-9])", r"\1 \2", protected)
        protected = re.sub(r"([A-Za-z0-9])([\u4e00-\u9fff])", r"\1 \2", protected)
        for token, url in url_placeholders.items():
            protected = protected.replace(token, url)
        return protected

    @classmethod
    def _dedent_paragraphs(cls, text: str) -> str:
        """Remove uniform accidental indentation per paragraph/code block without stripping only line 1."""
        blocks = text.split("\n\n")
        dedented = [textwrap.dedent(block).strip("\n") for block in blocks]
        return "\n\n".join(dedented)

    @classmethod
    def _normalize_taiwan_terms(cls, text: str) -> str:
        """Deterministically polish unambiguous Mainland tech terms, duplicate verbs, and CJK/ASCII spacing."""
        result = cls._dedent_paragraphs(text)
        for src, dst in cls._TW_TERM_REPLACEMENTS:
            if src in result:
                result = result.replace(src, dst)
        result = cls._normalize_pangu_spacing(result)
        # Clean up accidental spaces before Chinese punctuation or mid-line doubled spaces (preserving code indentation!)
        result = re.sub(r"[ \t]+([，。：？！、\)）])", r"\1", result)
        result = re.sub(r"(?<=\S)[ \t]{2,}", " ", result)
        return result.strip()

    @classmethod
    def _clean_hook(cls, text: str) -> str:
        """Normalize hook text for natural Threads first-line feel (Taiwan terms, no Markdown, no stiff period)."""
        cleaned = cls._normalize_taiwan_terms(cls._strip_markdown(text))
        return cleaned.rstrip("。.")

    @staticmethod
    def _format_instructions(target_format: str) -> str:
        if target_format == PostFormat.THREAD.value:
            return (
                "短串文（THREAD）：產出 2～3 則連發段落（segments 長度 2～3，總字數約 460～680 字），"
                "**只挑 1～2 個最深的真實實戰地雷一路講透**（例如一條完整攻擊鏈與對應的精準解法），"
                "絕對不要貪心把 4、5 個課本大綱全部塞進來寫成 OWASP 大全！"
                "每則只寫 1～2 個自然短段（約 150～250 字/則），刻意打破「每則固定三段、每段兩句」的講義對稱排版。"
            )
        return (
            "單篇短筆記（SINGLE）：產出 1 則正文（segments 長度必須為 1），"
            "加上開頭後總字數控制在 420 字以內，精簡有感。"
        )

    def _append_ai_tuning_record(
        self,
        *,
        post: Post,
        writing_style: str,
        topic: CurriculumTopic | None = None,
        news_item: NewsItem | None = None,
        source_excerpt: str = "",
        fact_check_summary: str | None = None,
        style_warnings: list[str] | None = None,
        is_regeneration: bool = False,
    ) -> None:
        """Persist every real generated draft (scheduled or manual) to JSONL for zero-waste AI tuning."""
        log_path = self._settings.ai_tuning_log_path
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            ordered_segments = [
                seg.body_text for seg in sorted(post.segments, key=lambda s: s.seq_order)
            ]
            record = {
                "timestamp": datetime.now(UTC).isoformat(),
                "post_id": post.id,
                "track": post.track,
                "post_format": post.post_format,
                "writing_style": writing_style,
                "is_regeneration": is_regeneration,
                "model": self._settings.llm_model,
                "topic_id": topic.id if topic else None,
                "topic_title": topic.title if topic else None,
                "news_id": news_item.id if news_item else None,
                "news_source": news_item.source_name if news_item else None,
                "news_title": news_item.title if news_item else None,
                "news_url": news_item.url if news_item else None,
                "source_excerpt": source_excerpt[:3000],
                "hook_options": list(post.hook_options_json or []),
                "segments": ordered_segments,
                "cheat_sheet": list(post.cheat_sheet_json or []),
                "fact_check_summary": fact_check_summary,
                "style_warnings": list(style_warnings or []),
            }
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            logger.exception("Failed to append AI-tuning log record for Post #%s", post.id)

    def _build_fact_checker_prompt(
        self,
        *,
        track_label: str,
        ground_truth_sources: str,
        draft: DraftGenerationOutput,
    ) -> str:
        hooks_block = "\n".join(f"{i}. {h}" for i, h in enumerate(draft.hook_options, start=1))
        segments_block = "\n\n".join(
            f"[段 {i}]\n{seg}" for i, seg in enumerate(draft.segments, start=1)
        )
        cheat_block = "\n".join(f"{i}. {c}" for i, c in enumerate(draft.cheat_sheet, start=1))
        try:
            return self._prompts.render(
                "fact_checker.md",
                track_label=track_label,
                ground_truth_sources=ground_truth_sources,
                draft_hooks=hooks_block,
                draft_segments=segments_block,
                draft_cheat_sheet=cheat_block,
            )
        except FileNotFoundError:
            return (
                f"你是嚴格的技術事實查核員，請檢查以下{track_label}草稿是否有任何事實錯誤、造假、腦補幻覺、"
                f"技術因果矛盾、角色分工反轉或跨段數字不一致。\n\n"
                f"【已查證來源】\n{ground_truth_sources}\n\n"
                f"【標題】\n{hooks_block}\n\n【正文】\n{segments_block}\n\n【小抄】\n{cheat_block}"
            )

    def _run_compliance(self, candidate: DraftGenerationOutput):
        enable_exploit_guard = (
            self._profile.config.enable_security_exploit_guard if self._profile else True
        )
        banned_phrases = (
            self._profile.config.banned_style_phrases if self._profile else None
        )
        texts_to_check = candidate.hook_options + candidate.segments + candidate.cheat_sheet
        if banned_phrases is not None:
            return check_compliance(
                texts_to_check,
                enable_exploit_guard=enable_exploit_guard,
                banned_style_phrases=banned_phrases,
            )
        return check_compliance(
            texts_to_check,
            enable_exploit_guard=enable_exploit_guard,
        )

    async def _verify_and_remediate_draft(
        self,
        session: Session,
        *,
        draft: DraftGenerationOutput,
        style_warnings: list[str],
        system_prompt: str,
        original_user_prompt: str,
        track_label: str,
        ground_truth_sources: str,
        target_id: str,
    ) -> tuple[DraftGenerationOutput, list[str], str | None]:
        """Run independent Stage-2 technical fact-checking and auto-fix any hallucinations."""
        if not self._settings.enable_fact_check_verifier:
            return draft, style_warnings, None

        verifier_system = (
            "你是零容忍技術事實查核與防幻覺審稿員。只關心技術正確性、來源忠實度與因果邏輯，"
            "絕不放過任何造假、腦補版本號/數據、機制張冠李戴或前後端角色反轉。"
        )
        warnings = list(style_warnings)

        allowed, _ = self._rate_limiter.check_llm_daily_quota(session)
        if not allowed:
            warnings.append("今日 LLM 額度已達上限，略過自動技術事實查核；發布前請手動核對來源。")
            return draft, warnings, "⏭️ 額度已滿略過自動查核（請手動核對來源）"

        self._rate_limiter.record_action(
            session,
            RateLimitAction.LLM_SAFETY_CHECK,
            target_id=f"factcheck:{target_id}",
            is_dry_run=self._settings.dry_run,
        )
        if not self._settings.dry_run:
            await asyncio.sleep(2.5)
        try:
            verdict = await self._llm.generate_structured(
                system_prompt=verifier_system,
                user_prompt=self._build_fact_checker_prompt(
                    track_label=track_label,
                    ground_truth_sources=ground_truth_sources,
                    draft=draft,
                ),
                schema=TechnicalFactCheckOutput,
                max_output_tokens=2048,
            )
        except Exception as exc:
            err_str = str(exc)
            if any(code in err_str for code in ("503", "UNAVAILABLE", "500", "502", "504")):
                logger.warning("Stage-2 fact-check skipped due to transient API error (%s): %s", target_id, exc)
                warnings.append("第二關技術查核遇 Gemini 暫時高負載 (503) 略過，發布前請核對來源連結與關鍵數字。")
                return draft, warnings, "⚠️ 第二關技術查核遇 Gemini 暫時高負載 (503) 已略過（初稿已保留，請手動核對來源）"
            raise
        if verdict.passed:
            return draft, warnings, "✅ 通過獨立技術查核（未發現幻覺、造假或技術矛盾）"

        issues = [*verdict.factual_errors, *verdict.unsupported_claims]
        issues_summary = "；".join(issues[:4]) if issues else "偵測到技術細節疑慮"
        logger.warning("Stage-2 fact-check flagged %s: %s", target_id, issues_summary)

        # Attempt 1 surgical auto-correction rewrite if quota allows
        can_rewrite, _ = self._rate_limiter.check_llm_daily_quota(session)
        if not can_rewrite:
            for item in issues[:4]:
                warnings.append(f"[技術查核警示] {item}")
            return (
                draft,
                warnings,
                f"🚨 查核發現 {len(issues)} 項技術疑慮（額度不足未自動改寫，請人工修正）",
            )

        self._rate_limiter.record_action(
            session,
            RateLimitAction.LLM_GENERATION,
            target_id=f"factfix:{target_id}",
            is_dry_run=self._settings.dry_run,
        )
        correction_prompt = (
            f"{original_user_prompt}\n\n"
            "=== [強制技術事實修正指令（最高優先）] ===\n"
            "你剛才產出的初稿未通過獨立技術事實查核，發現以下具體錯誤或未證實腦補：\n"
            + "\n".join(f"- {item}" for item in issues)
            + (
                f"\n\n具體修正方向：{verdict.correction_instructions}"
                if verdict.correction_instructions
                else ""
            )
            + "\n\n請保留自然台灣工程師語氣，**逐項精準修正上述所有技術錯誤並刪除任何無法查證的腦補細節**；"
            "不確定的版本號、數字或機制寧可不寫，絕不捏造。"
        )
        try:
            fixed_candidate = await self._llm.generate_structured(
                system_prompt=system_prompt,
                user_prompt=correction_prompt,
                schema=DraftGenerationOutput,
                max_output_tokens=self._settings.llm_max_output_tokens,
            )
        except Exception as exc:
            err_str = str(exc)
            if any(code in err_str for code in ("503", "UNAVAILABLE", "500", "502", "504")):
                logger.warning("Fact-fix rewrite hit transient error (%s); keeping draft with warnings.", target_id)
                for item in issues[:4]:
                    warnings.append(f"[技術查核警示] {item}")
                return draft, warnings, f"🚨 查核發現 {len(issues)} 項技術疑慮（自動重寫遇 503，請人工確認修正）"
            raise
        fixed_report = self._run_compliance(fixed_candidate)
        if not fixed_report.passed_hard_checks:
            logger.warning(
                "Fact-fix rewrite for %s failed hard compliance; keeping original with warnings.",
                target_id,
            )
            for item in issues[:4]:
                warnings.append(f"[技術查核警示] {item}")
            return draft, warnings, f"🚨 查核發現 {len(issues)} 項技術疑慮（請人工確認修正）"

        updated_warnings = list(fixed_report.style_warnings)
        # Preserve any non-style warnings (e.g. thin_source_warning)
        for existing_warn in warnings:
            if not existing_warn.startswith("包含禁用") and existing_warn not in updated_warnings:
                updated_warnings.append(existing_warn)

        # Final confirm verification pass if quota permits
        can_recheck, _ = self._rate_limiter.check_llm_daily_quota(session)
        if can_recheck:
            self._rate_limiter.record_action(
                session,
                RateLimitAction.LLM_SAFETY_CHECK,
                target_id=f"factrecheck:{target_id}",
                is_dry_run=self._settings.dry_run,
            )
            if not self._settings.dry_run:
                await asyncio.sleep(2.5)
            try:
                recheck = await self._llm.generate_structured(
                    system_prompt=verifier_system,
                    user_prompt=self._build_fact_checker_prompt(
                        track_label=track_label,
                        ground_truth_sources=ground_truth_sources,
                        draft=fixed_candidate,
                    ),
                    schema=TechnicalFactCheckOutput,
                    max_output_tokens=2048,
                )
            except Exception as exc:
                err_str = str(exc)
                if any(code in err_str for code in ("503", "UNAVAILABLE", "500", "502", "504")):
                    return (
                        fixed_candidate,
                        updated_warnings,
                        f"🛠️ 查核攔截 {len(issues)} 項瑕疵並已自動修正（二次複檢遇 503 略過，原問題：{issues_summary[:100]}）",
                    )
                raise
            if recheck.passed:
                return (
                    fixed_candidate,
                    updated_warnings,
                    f"🛠️ 查核攔截 {len(issues)} 項技術瑕疵並已自動修正複檢通過（原問題：{issues_summary[:120]}）",
                )
            remaining_issues = [*recheck.factual_errors, *recheck.unsupported_claims]
            for item in remaining_issues[:4]:
                updated_warnings.append(f"[複檢仍存技術疑慮] {item}")
            return (
                fixed_candidate,
                updated_warnings,
                f"🚨 已自動修正一次，但複檢仍有 {len(remaining_issues)} 項技術疑慮（請人工核對再發）",
            )

        return (
            fixed_candidate,
            updated_warnings,
            f"🛠️ 查核攔截 {len(issues)} 項技術瑕疵並已自動修正（額度不足略過二次複檢，原問題：{issues_summary[:100]}）",
        )

    async def generate_evergreen_draft(
        self,
        session: Session,
        *,
        topic_id: int | None = None,
        regenerate_post_id: int | None = None,
    ) -> GeneratedDraftBundle:
        """Generate (or regenerate) a mainline curriculum draft and persist it as DRAFT."""
        allowed, quota_msg = self._rate_limiter.check_llm_daily_quota(session)
        if not allowed:
            raise RateLimitExceededError(quota_msg)

        existing_post: Post | None = None
        if regenerate_post_id is not None:
            existing_post = session.get(Post, regenerate_post_id)
            if existing_post is None:
                raise ValueError(f"Post {regenerate_post_id} not found for regeneration")
            topic = existing_post.curriculum_topic
            if topic is None:
                raise ValueError(f"Post {regenerate_post_id} has no linked curriculum topic")
        else:
            topic = self.select_next_topic(session, topic_id=topic_id)
            if topic is None:
                raise ValueError("目前沒有待處理的課綱主題（所有課綱已完成或略過）。")

        fetched_sources = await self._research.fetch_sources(topic.authoritative_urls)
        memories = self.get_recent_memories(session, limit=5)
        memory_block = "\n".join(memories) if memories else "（這是第一篇學習筆記，尚無前文記憶。）"

        system_prompt = self._prompts.load("system_persona.md")
        chosen_style = random.choices(
            WRITING_STYLES,
            weights=[s.weight for s in WRITING_STYLES],
            k=1,
        )[0]
        user_prompt = self._prompts.render(
            "content_evergreen.md",
            topic_title=topic.title,
            angle_hint=topic.angle_hint,
            target_format=topic.target_format,
            format_instructions=self._format_instructions(topic.target_format),
            writing_style_instructions=chosen_style.instructions,
            ending_rule=chosen_style.ending_rule,
            recent_posts_memory=memory_block,
            verified_sources_context=ResearchFetcher.format_for_prompt(fetched_sources),
        )

        # Up to 2 attempts if a hard compliance red line is triggered
        last_error: Exception | None = None
        draft_output: DraftGenerationOutput | None = None
        style_warnings: list[str] = []

        for attempt in range(2):
            self._rate_limiter.record_action(
                session,
                RateLimitAction.LLM_GENERATION,
                target_id=f"topic:{topic.id}",
                is_dry_run=self._settings.dry_run,
            )
            prompt_for_attempt = user_prompt
            if attempt > 0 and last_error is not None:
                prompt_for_attempt += (
                    f"\n\n[系統修正提醒] 前一次輸出違反安全紅線：{last_error}。"
                    "請務必移除任何可執行攻擊語法與真實 IP/金鑰，僅保留原理與防禦說明。"
                )

            candidate = await self._llm.generate_structured(
                system_prompt=system_prompt,
                user_prompt=prompt_for_attempt,
                schema=DraftGenerationOutput,
                max_output_tokens=self._settings.llm_max_output_tokens,
            )
            enable_exploit_guard = (
                self._profile.config.enable_security_exploit_guard if self._profile else True
            )
            banned_phrases = (
                self._profile.config.banned_style_phrases if self._profile else None
            )
            texts_to_check = candidate.hook_options + candidate.segments + candidate.cheat_sheet
            report = (
                check_compliance(
                    texts_to_check,
                    enable_exploit_guard=enable_exploit_guard,
                    banned_style_phrases=banned_phrases,
                )
                if banned_phrases is not None
                else check_compliance(
                    texts_to_check,
                    enable_exploit_guard=enable_exploit_guard,
                )
            )
            if not report.passed_hard_checks:
                last_error = ComplianceViolationError(report.hard_violations)
                logger.warning("Draft attempt %d failed compliance: %s", attempt + 1, last_error)
                continue

            draft_output = candidate
            style_warnings = list(report.style_warnings)
            break

        if draft_output is None:
            session.commit()  # Keep LLM call ledger committed even on failure
            raise last_error or RuntimeError("Failed to generate compliant draft.")

        draft_output, style_warnings, fact_check_summary = await self._verify_and_remediate_draft(
            session,
            draft=draft_output,
            style_warnings=style_warnings,
            system_prompt=system_prompt,
            original_user_prompt=user_prompt,
            track_label=f"課綱技術筆記（{topic.title}）",
            ground_truth_sources=ResearchFetcher.format_for_prompt(fetched_sources),
            target_id=f"topic:{topic.id}",
        )

        # Enforce segment count sanity for SINGLE vs THREAD, strip Markdown, and normalize TW terms
        segments = [self._normalize_taiwan_terms(self._strip_markdown(seg)) for seg in draft_output.segments]
        hook_options = [self._clean_hook(h) for h in draft_output.hook_options]
        effective_format = topic.target_format

        if topic.target_format == PostFormat.SINGLE.value and len(segments) > 1:
            segments = ["\n\n".join(segments)]
        elif topic.target_format == PostFormat.THREAD.value and len(segments) > 1:
            # Smart anti-padding guard: if the entire thread + longest hook easily fits in one post
            # (<= 440 chars), collapse it into a clean SINGLE post instead of splitting tiny blurbs.
            merged = "\n\n".join(segments)
            max_hook_len = max((len(h) for h in hook_options), default=0)
            if len(merged) + max_hook_len + 2 <= 440:
                logger.info(
                    "Collapsing short THREAD (%d chars total) into SINGLE post for topic Day %d.",
                    len(merged) + max_hook_len + 2,
                    topic.day_number,
                )
                segments = [merged]
                effective_format = PostFormat.SINGLE.value

        grounded_refs = self._ground_references(draft_output, fetched_sources)

        if existing_post is not None:
            post = existing_post
            post.post_format = effective_format
            post.status = PostStatus.DRAFT.value
            post.cheat_sheet_json = draft_output.cheat_sheet
            post.references_json = grounded_refs
            post.hook_options_json = hook_options
            post.selected_hook_index = None
            post.custom_override_text = None
            post.memory_summary = draft_output.memory_summary
            post.segments.clear()
            session.flush()
        else:
            post = Post(
                idempotency_key=f"evergreen-d{topic.day_number}-{uuid.uuid4().hex[:12]}",
                track=PostTrack.EVERGREEN.value,
                curriculum_topic_id=topic.id,
                post_format=effective_format,
                status=PostStatus.DRAFT.value,
                cheat_sheet_json=draft_output.cheat_sheet,
                references_json=grounded_refs,
                hook_options_json=hook_options,
                memory_summary=draft_output.memory_summary,
            )
            session.add(post)
            session.flush()
            topic.status = TopicStatus.DRAFTED.value

        for idx, seg_text in enumerate(segments, start=1):
            post.segments.append(
                PostSegment(
                    post_id=post.id,
                    seq_order=idx,
                    body_text=seg_text,
                    status=SegmentStatus.PENDING.value,
                )
            )

        session.commit()
        session.refresh(post)
        session.refresh(topic)
        _ = list(post.segments)
        self._append_ai_tuning_record(
            post=post,
            writing_style=chosen_style.name,
            topic=topic,
            source_excerpt=ResearchFetcher.format_for_prompt(fetched_sources),
            fact_check_summary=fact_check_summary,
            style_warnings=style_warnings,
            is_regeneration=regenerate_post_id is not None,
        )
        return GeneratedDraftBundle(
            post=post,
            topic=topic,
            style_warnings=style_warnings,
            fact_check_summary=fact_check_summary,
        )

    async def generate_news_draft(
        self,
        session: Session,
        *,
        news_item_id: int | None = None,
        regenerate_post_id: int | None = None,
        sync_rss: bool = True,
    ) -> GeneratedDraftBundle:
        """Fetch latest RSS news and generate a commentary draft (20% news track)."""
        allowed, quota_msg = self._rate_limiter.check_llm_daily_quota(session)
        if not allowed:
            raise RateLimitExceededError(quota_msg)

        existing_post: Post | None = None
        if regenerate_post_id is not None:
            existing_post = session.get(Post, regenerate_post_id)
            if existing_post is None:
                raise ValueError(f"Post {regenerate_post_id} not found for regeneration")
            news_item = existing_post.news_item
            if news_item is None:
                raise ValueError(f"Post {regenerate_post_id} has no linked news item")
        else:
            if news_item_id is not None:
                news_item = session.get(NewsItem, news_item_id)
            else:
                if sync_rss and self._rss_fetcher is not None:
                    await self._rss_fetcher.sync_feeds(session)
                news_item = RSSFetcher.select_top_news_item(session)
            if news_item is None:
                raise ValueError("目前沒有抓到符合關鍵字的新資安消息（RSS 暫無未處理新文章）。")

        # Prefer full RSS content:encoded / live article excerpt (whichever is richer)
        cached_summary = (
            self._rss_fetcher.get_cached_summary(news_item.guid) if self._rss_fetcher else ""
        )
        live_excerpt = ""
        if len(cached_summary) < 800:
            article_fetcher = ResearchFetcher(trusted_domains=[], max_chars_per_source=4000)
            fetched_sources = await article_fetcher.fetch_sources(
                [{"title": news_item.title, "url": news_item.url}]
            )
            if fetched_sources and fetched_sources[0].fetched_live:
                live_excerpt = fetched_sources[0].excerpt

        combined_summary = (
            cached_summary
            if len(cached_summary) >= len(live_excerpt)
            else live_excerpt
        )
        thin_source_warning = len(combined_summary) < 300
        if not combined_summary:
            combined_summary = "(僅提供原始新聞標題與連結，請勿腦補未證實細節)"

        memories = self.get_recent_memories(session, limit=5)
        memory_block = "\n".join(memories) if memories else "（尚無前文記憶。）"
        if news_item.published_at:
            pub_utc = (
                news_item.published_at.replace(tzinfo=UTC)
                if news_item.published_at.tzinfo is None
                else news_item.published_at.astimezone(UTC)
            )
            days_ago = max(0, (datetime.now(UTC) - pub_utc).days)
            age_note = (
                f"（距今約 {days_ago} 天，已超過 14 天，請改用回顧／實務複查口吻，禁止假裝剛爆出！）"
                if days_ago > 14
                else f"（距今約 {days_ago} 天，屬近期消息）"
            )
            published_str = f"{pub_utc.strftime('%Y-%m-%d %H:%M UTC')} {age_note}"
        else:
            published_str = "近期"

        system_prompt = self._prompts.load("system_persona.md")
        chosen_news_style = random.choices(
            NEWS_STYLES,
            weights=[s.weight for s in NEWS_STYLES],
            k=1,
        )[0]
        user_prompt = self._prompts.render(
            "content_news.md",
            news_source=news_item.source_name,
            news_title=news_item.title,
            news_url=news_item.url,
            news_published_at=published_str,
            news_summary=combined_summary,
            news_style_instructions=chosen_news_style.instructions,
            ending_rule=chosen_news_style.ending_rule,
            recent_posts_memory=memory_block,
        )

        last_error: Exception | None = None
        draft_output: DraftGenerationOutput | None = None
        style_warnings: list[str] = []

        for attempt in range(2):
            self._rate_limiter.record_action(
                session,
                RateLimitAction.LLM_GENERATION,
                target_id=f"news:{news_item.id}",
                is_dry_run=self._settings.dry_run,
            )
            prompt_for_attempt = user_prompt
            if attempt > 0 and last_error is not None:
                prompt_for_attempt += (
                    f"\n\n[系統修正提醒] 前一次輸出違反安全紅線：{last_error}。"
                    "請移除任何攻擊語法或未去識別化敏感資料，僅保留原理與防禦評論。"
                )

            candidate = await self._llm.generate_structured(
                system_prompt=system_prompt,
                user_prompt=prompt_for_attempt,
                schema=DraftGenerationOutput,
                max_output_tokens=self._settings.llm_max_output_tokens,
            )
            enable_exploit_guard = (
                self._profile.config.enable_security_exploit_guard if self._profile else True
            )
            banned_phrases = (
                self._profile.config.banned_style_phrases if self._profile else None
            )
            texts_to_check = candidate.hook_options + candidate.segments + candidate.cheat_sheet
            report = (
                check_compliance(
                    texts_to_check,
                    enable_exploit_guard=enable_exploit_guard,
                    banned_style_phrases=banned_phrases,
                )
                if banned_phrases is not None
                else check_compliance(
                    texts_to_check,
                    enable_exploit_guard=enable_exploit_guard,
                )
            )
            if not report.passed_hard_checks:
                last_error = ComplianceViolationError(report.hard_violations)
                logger.warning("News draft attempt %d failed compliance: %s", attempt + 1, last_error)
                continue

            draft_output = candidate
            style_warnings = list(report.style_warnings)
            if thin_source_warning:
                style_warnings.append(
                    "此篇僅抓到簡短導言（未取得新聞全文），發布前建議點來源連結核對細節"
                )
            break

        if draft_output is None:
            session.commit()
            raise last_error or RuntimeError("Failed to generate compliant news draft.")

        news_ground_truth = (
            f"來源：{news_item.source_name}\n"
            f"標題：{news_item.title}\n"
            f"連結：{news_item.url}\n"
            f"發布時間：{published_str}\n"
            f"原文摘要／全文：\n{combined_summary}"
        )
        draft_output, style_warnings, fact_check_summary = await self._verify_and_remediate_draft(
            session,
            draft=draft_output,
            style_warnings=style_warnings,
            system_prompt=system_prompt,
            original_user_prompt=user_prompt,
            track_label=f"資安時事新聞（{news_item.source_name}）",
            ground_truth_sources=news_ground_truth,
            target_id=f"news:{news_item.id}",
        )

        segments = [self._normalize_taiwan_terms(self._strip_markdown(seg)) for seg in draft_output.segments]
        hook_options = [self._clean_hook(h) for h in draft_output.hook_options]
        if len(segments) > 1:
            segments = ["\n\n".join(segments)]

        normalized_news_url = (
            "https://" + news_item.url[len("http://") :]
            if news_item.url.startswith("http://")
            else news_item.url
        )
        grounded_refs = [
            {"title": f"{news_item.source_name}｜{news_item.title}", "url": normalized_news_url}
        ]

        # Always append clean verified source & URL to news posts (short natural label, not raw RSS title)
        source_footer = f"來源：{news_item.source_name}\n{normalized_news_url}"
        final_segments = list(segments)
        if final_segments and normalized_news_url not in final_segments[-1]:
            final_segments[-1] = f"{final_segments[-1].rstrip()}\n\n{source_footer}"

        if existing_post is not None:
            post = existing_post
            post.status = PostStatus.DRAFT.value
            post.cheat_sheet_json = draft_output.cheat_sheet
            post.references_json = grounded_refs
            post.hook_options_json = hook_options
            post.selected_hook_index = None
            post.custom_override_text = None
            post.memory_summary = draft_output.memory_summary
            post.segments.clear()
            session.flush()
        else:
            post = Post(
                idempotency_key=f"news-{news_item.id}-{uuid.uuid4().hex[:12]}",
                track=PostTrack.NEWS.value,
                news_item_id=news_item.id,
                post_format=PostFormat.SINGLE.value,
                status=PostStatus.DRAFT.value,
                cheat_sheet_json=draft_output.cheat_sheet,
                references_json=grounded_refs,
                hook_options_json=hook_options,
                memory_summary=draft_output.memory_summary,
            )
            session.add(post)
            session.flush()
            news_item.status = "USED"

        for idx, seg_text in enumerate(final_segments, start=1):
            post.segments.append(
                PostSegment(
                    post_id=post.id,
                    seq_order=idx,
                    body_text=seg_text,
                    status=SegmentStatus.PENDING.value,
                )
            )

        session.commit()
        session.refresh(post)
        session.refresh(news_item)
        _ = list(post.segments)
        self._append_ai_tuning_record(
            post=post,
            writing_style=chosen_news_style.name,
            news_item=news_item,
            source_excerpt=combined_summary,
            fact_check_summary=fact_check_summary,
            style_warnings=style_warnings,
            is_regeneration=regenerate_post_id is not None,
        )
        return GeneratedDraftBundle(
            post=post,
            news_item=news_item,
            style_warnings=style_warnings,
            fact_check_summary=fact_check_summary,
        )

    async def regenerate_draft(self, session: Session, *, post_id: int) -> GeneratedDraftBundle:
        """Regenerate either an evergreen curriculum post or a news commentary post."""
        post = session.get(Post, post_id)
        if post is None:
            raise ValueError(f"Post {post_id} not found")
        if post.track == PostTrack.NEWS.value:
            return await self.generate_news_draft(session, regenerate_post_id=post_id, sync_rss=False)
        return await self.generate_evergreen_draft(session, regenerate_post_id=post_id)

    async def generate_daily_draft(
        self,
        session: Session,
        *,
        rng: random.Random | None = None,
    ) -> GeneratedDraftBundle:
        """Dual-track daily selector: 20% breaking news commentary (when configured), 80% evergreen."""
        news_ratio = self._profile.config.news_ratio if self._profile else 0.0
        has_feeds = bool(self._rss_fetcher and self._profile and self._profile.config.rss_feeds)
        generator = rng or random.Random()

        if has_feeds and news_ratio > 0 and generator.random() < news_ratio:
            try:
                return await self.generate_news_draft(session, sync_rss=True)
            except ValueError as exc:
                logger.info("No eligible breaking news (%s); falling back to evergreen track.", exc)

        return await self.generate_evergreen_draft(session)

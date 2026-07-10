"""Main orchestrator coordinating the entire workflow."""

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, List, Dict
import httpx
from rich.console import Console

from .models import Config, ContentItem, DedupConfig
from .storage.manager import StorageManager
from .services.email import EmailManager
from .services.webhook import WebhookNotifier
from .scrapers.github import GitHubScraper
from .scrapers.hackernews import HackerNewsScraper
from .scrapers.rss import RSSScraper
from .scrapers.reddit import RedditScraper
from .scrapers.telegram import TelegramScraper
from .scrapers.twitter import TwitterScraper
from .scrapers.openbb import OpenBBScraper
from .scrapers.ossinsight import OSSInsightScraper
from .ai.client import create_ai_client
from .ai.analyzer import ContentAnalyzer
from .ai.summarizer import DailySummarizer
from .ai.enricher import ContentEnricher
from .ai.classifier import ContentClassifier
from .ai.tokens import get_usage_snapshot
from .ai.deduplicator import NewsDeduplicator, normalize_url
from .exporter import build_news_export
from .time_utils import report_date, to_report_time


FILTER_CATEGORY_ALIASES = {
    "world-news": "world",
    "china-news": "china",
    "china-geopolitics": "china",
    "business-news": "finance",
    "finance": "finance",
    "markets": "finance",
    "macro-livelihood": "livelihood",
    "livelihood": "livelihood",
    "government-policy": "policy",
    "policy-interpretation": "policy",
    "policy": "policy",
    "real-estate": "real_estate",
    "real_estate": "real_estate",
    "housing": "real_estate",
    "property": "real_estate",
    "shenzhen": "shenzhen",
    "shenzhen-policy": "shenzhen",
    "shenzhen-housing": "shenzhen",
    "semiconductors": "semiconductors",
    "github-trending": "github",
    "linux-kernel": "software",
    "ai-tools": "ai",
}

FILTER_KEYWORD_CATEGORIES = [
    (
        "semiconductors",
        (
            "semiconductor",
            "chip",
            "foundry",
            "wafer",
            "hbm",
            "gpu",
            "tsmc",
            "asml",
            "lithography",
            "eda",
            "export control",
            "半导体",
            "芯片",
            "晶圆",
            "先进制程",
            "光刻",
            "封装",
        ),
    ),
    (
        "ai",
        (
            "ai",
            "llm",
            "model",
            "inference",
            "machine learning",
            "openai",
            "anthropic",
            "deepseek",
            "qwen",
            "agent",
            "人工智能",
            "大模型",
            "机器学习",
            "推理",
            "智能体",
            "多模态",
        ),
    ),
]


def infer_filter_category(item: ContentItem) -> str:
    """Infer a coarse category before the final AI classification pass."""
    meta = item.metadata or {}
    ai_category = str(meta.get("ai_category") or "").lower()
    if ai_category:
        return FILTER_CATEGORY_ALIASES.get(ai_category, ai_category)

    source_category = str(meta.get("category") or "").lower()
    source_category_alias = FILTER_CATEGORY_ALIASES.get(source_category)
    if source_category_alias in {"ai", "semiconductors"}:
        return source_category_alias

    subreddit = str(meta.get("subreddit") or "").lower()
    ai_subreddits = {
        "machinelearning",
        "localllama",
        "stablediffusion",
        "artificial",
        "openai",
        "chatgpt",
        "chatgptcoding",
    }
    if subreddit in ai_subreddits:
        return "ai"

    feed_name = str(meta.get("feed_name") or "").lower()
    tags = " ".join(str(tag).lower() for tag in (item.ai_tags or []))
    haystack = " ".join(
        [
            item.title.lower(),
            item.ai_summary.lower() if item.ai_summary else "",
            item.source_type.value,
            source_category,
            subreddit,
            feed_name,
            tags,
        ]
    )
    for category, keywords in FILTER_KEYWORD_CATEGORIES:
        if any(keyword in haystack for keyword in keywords):
            return category

    if source_category_alias:
        return source_category_alias

    if item.source_type.value == "github":
        return "github"

    if item.source_type.value == "hackernews":
        return "software"
    return source_category or "other"


class HorizonOrchestrator:
    """Orchestrates the complete workflow for content aggregation and analysis."""

    def __init__(self, config: Config, storage: StorageManager):
        """Initialize orchestrator.

        Args:
            config: Application configuration
            storage: Storage manager
        """
        self.config = config
        self.storage = storage
        self.console = Console()
        self.email_manager = EmailManager(config.email, console=self.console) if config.email else None
        self.webhook_notifier = (
            WebhookNotifier(config.webhook, console=self.console)
            if config.webhook and config.webhook.enabled
            else None
        )
        self._last_dedup_audit: Dict[str, Any] = {}

    async def run(self, force_hours: int = None) -> None:
        """Execute the complete workflow.

        Args:
            force_hours: Optional override for time window in hours
        """
        self.console.print("[bold cyan]🌅 Horizon - Starting aggregation...[/bold cyan]\n")
        self._last_dedup_audit = {}

        # Check email subscriptions if configured
        if (
            self.email_manager
            and self.config.email
            and self.config.email.enabled
            and self.config.email.imap_enabled
        ):
            self.console.print("📧 Checking for new email subscriptions...")
            self.email_manager.check_subscriptions(self.storage)

        try:
            # 1. Determine time window
            since = self._determine_time_window(force_hours)
            fetch_window_hours = force_hours or self.config.filtering.time_window_hours
            local_since = to_report_time(since)
            self.console.print(
                "Fetching content since: "
                f"{since.strftime('%Y-%m-%d %H:%M:%S')} UTC "
                f"({local_since.strftime('%Y-%m-%d %H:%M:%S')} Asia/Shanghai)\n"
            )

            # 2. Fetch content from all sources
            all_items = await self.fetch_all_sources(since)
            self.console.print(f"📥 Fetched {len(all_items)} items from all sources\n")

            if not all_items:
                self.console.print("[yellow]No new content found. Exiting.[/yellow]")
                return

            # 3. Merge cross-source duplicates (same URL from different sources)
            merged_items = self.merge_cross_source_duplicates(all_items)
            if len(merged_items) < len(all_items):
                self.console.print(
                    f"🔗 Merged {len(all_items) - len(merged_items)} cross-source duplicates "
                    f"→ {len(merged_items)} unique items\n"
                )

            # 4. Analyze with AI
            analyzed_items = await self._analyze_content(merged_items)
            self.console.print(f"🤖 Analyzed {len(analyzed_items)} items with AI\n")

            # 5. Apply score thresholds first, without category caps. This leaves
            # room for deduplication to refill category slots with unique items.
            score_eligible_items = self._score_filter_items(analyzed_items)
            self.console.print(
                f"{len(score_eligible_items)} items passed score filters "
                f"({self._score_filter_summary()})\n"
            )

            # 5.5 Current-run event deduplication happens before category caps.
            deduped_items = await self.merge_topic_duplicates(score_eligible_items)
            if len(deduped_items) < len(score_eligible_items):
                self.console.print(
                    f"🧹 Removed {len(score_eligible_items) - len(deduped_items)} "
                    f"current-run duplicates → {len(deduped_items)} candidates\n"
                )

            # 5.6 Suppress high-confidence repeats from recent runs, then apply
            # category caps to the genuinely unique candidate set.
            deduped_items = await self._filter_historical_duplicates(deduped_items)
            important_items = self._apply_category_limits(deduped_items)
            self.console.print(
                f"Selected {len(important_items)} items after dedup and category limits\n"
            )

            # 5.7 Optional second-stage Twitter reply expansion + targeted re-analysis
            await self._expand_twitter_discussion(important_items)

            # Show per-sub-source selection breakdown
            selected_counts: Dict[str, int] = defaultdict(int)
            for item in important_items:
                key = f"{item.source_type.value}/{self._sub_source_label(item)}"
                selected_counts[key] += 1
            for source_key, count in sorted(selected_counts.items()):
                self.console.print(f"      • {source_key}: {count}")
            self.console.print("")

            # 6. Search related stories + enrich with background knowledge (2nd AI pass)
            await self._enrich_important_items(important_items)

            # 7. Classify selected items into briefing sections
            await self._classify_important_items(important_items)

            # Keep a compact event history and an auditable record of decisions.
            today = report_date()
            self._persist_dedup_state(important_items, today)

            # 8. Export selected items as structured JSON for downstream workflows
            self._export_structured_items(
                important_items=important_items,
                date=today,
                total_fetched=len(all_items),
                total_analyzed=len(analyzed_items),
                fetch_window_hours=fetch_window_hours,
            )

            # 9. Generate and save daily summaries for each configured language
            for lang in self.config.ai.languages:
                summarizer = DailySummarizer()
                summary = await summarizer.generate_summary(important_items, today, len(all_items), language=lang)

                # Save to data/summaries/
                summary_path = self.storage.save_daily_summary(today, summary, language=lang)
                self.console.print(f"💾 Saved {lang.upper()} summary to: {summary_path}\n")

                # Copy to docs/ for GitHub Pages
                try:
                    from pathlib import Path

                    post_filename = f"{today}-summary-{lang}.md"
                    posts_dir = Path("docs/_posts")
                    posts_dir.mkdir(parents=True, exist_ok=True)

                    dest_path = posts_dir / post_filename

                    # Add Jekyll front matter
                    front_matter = (
                        "---\n"
                        "layout: default\n"
                        f"title: \"Horizon Summary: {today} ({lang.upper()})\"\n"
                        f"date: {today}\n"
                        f"lang: {lang}\n"
                        "---\n\n"
                    )

                    # Strip leading H1 header to avoid duplication with Jekyll title
                    summary_content = summary
                    first_line = summary_content.strip().split("\n")[0]
                    if first_line.startswith("# "):
                        parts = summary_content.split("\n", 1)
                        if len(parts) > 1:
                            summary_content = parts[1].strip()

                    with open(dest_path, "w", encoding="utf-8") as f:
                        f.write(front_matter + summary_content)

                    self.console.print(f"📄 Copied {lang.upper()} summary to GitHub Pages: {dest_path}\n")
                except Exception as e:
                    self.console.print(f"[yellow]⚠️  Failed to copy {lang.upper()} summary to docs/: {e}[/yellow]\n")

                # Send email if configured
                if self.email_manager and self.config.email and self.config.email.enabled:
                    self.console.print(f"📧 Sending {lang.upper()} email summary...")
                    subscribers = self.storage.load_subscribers()
                    subject = f"Horizon Summary ({lang.upper()}) - {today}"
                    self.email_manager.send_daily_summary(summary, subject, subscribers)

                # Send webhook notification if configured
                if self.webhook_notifier:
                    await self.webhook_notifier.send_daily_summary(
                        summary=summary,
                        important_items=important_items,
                        all_items_count=len(all_items),
                        date=today,
                        lang=lang,
                        summarizer=summarizer,
                    )

            self.console.print("[bold green]✅ Horizon completed successfully![/bold green]")
            usage = get_usage_snapshot()
            if usage.total_tokens > 0:
                self.console.print(
                    f"\n🧮 Token usage this run: "
                    f"{usage.total_tokens} tokens "
                    f"(input: {usage.total_input_tokens}, output: {usage.total_output_tokens})"
                )
                for provider, u in sorted(usage.per_provider.items()):
                    if u.total <= 0:
                        continue
                    self.console.print(
                        f"   • {provider}: {u.total} tokens "
                        f"(in: {u.input_tokens}, out: {u.output_tokens})"
                    )

        except Exception as e:
            self.console.print(f"[bold red]❌ Error: {e}[/bold red]")

            # Send webhook failure notification if configured
            if self.webhook_notifier:
                await self.webhook_notifier.send_failure(
                    date=report_date(),
                    error_message=str(e),
                )

            raise

    def _determine_time_window(self, force_hours: int = None) -> datetime:
        if force_hours:
            since = datetime.now(timezone.utc) - timedelta(hours=force_hours)
        else:
            hours = self.config.filtering.time_window_hours
            since = datetime.now(timezone.utc) - timedelta(hours=hours)
        return since

    def _score_filter_items(self, analyzed_items: List[ContentItem]) -> List[ContentItem]:
        """Apply score thresholds without consuming category limits."""
        default_threshold = self.config.filtering.ai_score_threshold
        category_thresholds = (
            getattr(self.config.filtering, "category_score_thresholds", {}) or {}
        )

        selected_items: List[ContentItem] = []
        for item in analyzed_items:
            if item.ai_score is None:
                continue

            category = infer_filter_category(item)
            threshold = category_thresholds.get(category, default_threshold)
            if item.ai_score >= threshold:
                selected_items.append(item)

        return sorted(selected_items, key=lambda x: x.ai_score or 0, reverse=True)

    def _apply_category_limits(self, items: List[ContentItem]) -> List[ContentItem]:
        """Apply per-category caps after all duplicate filtering is complete."""
        category_limits = getattr(self.config.filtering, "category_limits", {}) or {}
        grouped_items: Dict[str, List[ContentItem]] = defaultdict(list)
        for item in items:
            grouped_items[infer_filter_category(item)].append(item)

        selected_items: List[ContentItem] = []
        for category, items in grouped_items.items():
            items.sort(key=lambda x: x.ai_score or 0, reverse=True)
            limit = category_limits.get(category)
            if limit and limit > 0:
                items = items[:limit]
            selected_items.extend(items)

        selected_items.sort(key=lambda x: x.ai_score or 0, reverse=True)
        return selected_items

    def _select_important_items(self, analyzed_items: List[ContentItem]) -> List[ContentItem]:
        """Apply the legacy score-and-cap selection API."""
        return self._apply_category_limits(self._score_filter_items(analyzed_items))

    def _dedup_config(self) -> DedupConfig:
        config = getattr(self.config, "dedup", None)
        return config if isinstance(config, DedupConfig) else DedupConfig()

    def _make_deduplicator(self, client: Any) -> NewsDeduplicator:
        return NewsDeduplicator(
            client=client,
            config=self._dedup_config(),
            category_resolver=infer_filter_category,
        )

    async def _filter_historical_duplicates(self, items: List[ContentItem]) -> List[ContentItem]:
        """Apply the recent-history gate, failing open on storage or AI errors."""
        config = self._dedup_config()
        if not config.enabled or not items:
            return items
        if not hasattr(self.storage, "load_dedup_history"):
            return items

        try:
            history = self.storage.load_dedup_history()
            if not history.get("events"):
                return items
            client = create_ai_client(self.config.ai)
            result = await self._make_deduplicator(client).deduplicate_against_history(
                items, history
            )
            self._last_dedup_audit["history"] = result["audit"]
            removed = len(result["audit"].get("would_remove_ids", []))
            if removed:
                mode_label = "would suppress" if config.mode == "audit" else "suppressed"
                self.console.print(
                    f"🕘 Historical dedup: {mode_label} {removed} repeated items\n"
                )
            return result["items"]
        except Exception as exc:
            self._last_dedup_audit.setdefault("history", {})["errors"] = [str(exc)]
            self.console.print(f"[yellow]  history dedup failed, passing items through: {exc}[/yellow]")
            return items

    def _persist_dedup_state(self, items: List[ContentItem], date: str) -> None:
        """Persist event representatives and the run-level dedup audit."""
        config = self._dedup_config()
        if not config.enabled or not hasattr(self.storage, "load_dedup_history"):
            return
        try:
            history = self.storage.load_dedup_history()
            # Updating history is deterministic and does not need another AI call.
            updated = self._make_deduplicator(None).update_history(history, items)
            self.storage.save_dedup_history(updated)
            current_audit = self._last_dedup_audit.get("current", {})
            history_audit = self._last_dedup_audit.get("history", {})
            category_counts: Dict[str, int] = defaultdict(int)
            dedup_group_counts: Dict[str, int] = defaultdict(int)
            for item in items:
                category_counts[infer_filter_category(item)] += 1
                group_id = item.metadata.get("dedup_group")
                if group_id:
                    dedup_group_counts[str(group_id)] += 1
            residual_duplicates = sum(
                max(0, count - 1) for count in dedup_group_counts.values()
            )
            output_repetition_rate = (
                residual_duplicates / len(items) if items else 0.0
            )
            audit = {
                "date": date,
                "mode": config.mode,
                "current": current_audit,
                "history": history_audit,
                "emitted_count": len(items),
                "metrics": {
                    "current_run_input_count": current_audit.get("input_count", 0),
                    "current_run_would_remove_count": len(
                        current_audit.get("would_remove_ids", [])
                    ),
                    "current_run_removed_count": len(current_audit.get("removed_ids", [])),
                    "historical_would_suppress_count": len(
                        history_audit.get("would_remove_ids", [])
                    ),
                    "historical_suppressed_count": len(history_audit.get("removed_ids", [])),
                    "per_category_counts": dict(sorted(category_counts.items())),
                    # These three quality metrics require a labeled replay set;
                    # the audit artifact is the input for that evaluation.
                    "duplicate_precision": None,
                    "duplicate_recall": None,
                    "false_merge_rate": None,
                    "output_repetition_rate": output_repetition_rate,
                },
            }
            path = self.storage.save_dedup_audit(date, audit)
            self.console.print(f"🧾 Saved dedup audit to: {path}\n")
        except Exception as exc:
            self.console.print(f"[yellow]  failed to persist dedup state: {exc}[/yellow]")

    def _score_filter_summary(self) -> str:
        default_threshold = self.config.filtering.ai_score_threshold
        category_thresholds = (
            getattr(self.config.filtering, "category_score_thresholds", {}) or {}
        )
        category_limits = getattr(self.config.filtering, "category_limits", {}) or {}

        parts = [f"default >= {default_threshold}"]
        if category_thresholds:
            overrides = ", ".join(
                f"{category} >= {threshold}"
                for category, threshold in sorted(category_thresholds.items())
            )
            parts.append(f"overrides: {overrides}")
        if category_limits:
            caps = ", ".join(
                f"{category} <= {limit}"
                for category, limit in sorted(category_limits.items())
            )
            parts.append(f"caps: {caps}")
        return "; ".join(parts)

    def _export_structured_items(
        self,
        *,
        important_items: List[ContentItem],
        date: str,
        total_fetched: int,
        total_analyzed: int,
        fetch_window_hours: int,
    ) -> None:
        exports_config = getattr(self.config, "exports", None)
        if not exports_config or not exports_config.enabled:
            return

        try:
            payload = build_news_export(
                items=important_items,
                date=date,
                total_fetched=total_fetched,
                total_analyzed=total_analyzed,
                fetch_window_hours=fetch_window_hours,
                languages=self.config.ai.languages,
                profile=exports_config.profile,
                workflow=exports_config.workflow,
                category_resolver=infer_filter_category,
            )
            dated_path, latest_path = self.storage.save_news_export(
                date=date,
                payload=payload,
                profile=exports_config.profile,
            )
            self.console.print(
                f"💾 Exported structured news JSON to: {dated_path} "
                f"(latest: {latest_path})\n"
            )
        except Exception as exc:
            self.console.print(
                f"[yellow]⚠️  Failed to export structured news JSON: {exc}[/yellow]\n"
            )

    async def fetch_all_sources(self, since: datetime) -> List[ContentItem]:
        """Fetch content from all configured sources.

        This is a stable stage entry point for integrations such as MCP.

        Args:
            since: Fetch items published after this time

        Returns:
            List[ContentItem]: All fetched items
        """
        async with httpx.AsyncClient(timeout=30.0) as client:
            tasks = []

            # GitHub sources
            if self.config.sources.github:
                github_scraper = GitHubScraper(self.config.sources.github, client)
                tasks.append(self._fetch_with_progress("GitHub", github_scraper, since))

            # Hacker News
            if self.config.sources.hackernews.enabled:
                hn_scraper = HackerNewsScraper(self.config.sources.hackernews, client)
                tasks.append(self._fetch_with_progress("Hacker News", hn_scraper, since))

            # RSS feeds
            if self.config.sources.rss:
                rss_scraper = RSSScraper(self.config.sources.rss, client)
                tasks.append(self._fetch_with_progress("RSS Feeds", rss_scraper, since))

            # Reddit
            if self.config.sources.reddit.enabled:
                reddit_scraper = RedditScraper(self.config.sources.reddit, client)
                tasks.append(self._fetch_with_progress("Reddit", reddit_scraper, since))

            # Telegram
            if self.config.sources.telegram.enabled:
                telegram_scraper = TelegramScraper(self.config.sources.telegram, client)
                tasks.append(self._fetch_with_progress("Telegram", telegram_scraper, since))

            # Twitter
            if self.config.sources.twitter and self.config.sources.twitter.enabled:
                twitter_scraper = TwitterScraper(self.config.sources.twitter, client)
                tasks.append(self._fetch_with_progress("Twitter", twitter_scraper, since))

            # OpenBB (financial news / filings via the OpenBB Platform SDK)
            if self.config.sources.openbb and self.config.sources.openbb.enabled:
                openbb_scraper = OpenBBScraper(self.config.sources.openbb, client)
                tasks.append(self._fetch_with_progress("OpenBB", openbb_scraper, since))

            # OSS Insight trending repos
            if self.config.sources.ossinsight and self.config.sources.ossinsight.enabled:
                oss_scraper = OSSInsightScraper(self.config.sources.ossinsight, client)
                tasks.append(self._fetch_with_progress("OSS Insight", oss_scraper, since))

            # Fetch all concurrently
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # Flatten results
            all_items = []
            for result in results:
                if isinstance(result, Exception):
                    self.console.print(f"[red]Error fetching source: {result}[/red]")
                elif isinstance(result, list):
                    all_items.extend(result)

            return all_items

    async def _fetch_with_progress(self, name: str, scraper, since: datetime) -> List[ContentItem]:
        """Fetch from a scraper with progress indication.

        Args:
            name: Source name for display
            scraper: Scraper instance
            since: Fetch items after this time

        Returns:
            List[ContentItem]: Fetched items
        """
        self.console.print(f"🔍 Fetching from {name}...")
        items = await scraper.fetch(since)
        self.console.print(f"   Found {len(items)} items from {name}")

        # Show per-sub-source breakdown when there are multiple sub-sources
        sub_counts: Dict[str, int] = defaultdict(int)
        for item in items:
            sub_counts[self._sub_source_label(item)] += 1
        if len(sub_counts) > 1:
            for sub, count in sorted(sub_counts.items()):
                self.console.print(f"      • {sub}: {count}")

        return items

    @staticmethod
    def _sub_source_label(item: ContentItem) -> str:
        """Return a human-readable sub-source label for an item."""
        meta = item.metadata
        if meta.get("subreddit"):
            return f"r/{meta['subreddit']}"
        if meta.get("feed_name"):
            return meta["feed_name"]
        if meta.get("channel"):
            return f"@{meta['channel']}"
        if meta.get("period") and meta.get("repo"):
            return f"ossinsight:{meta.get('primary_language', 'all')}"
        if meta.get("repo"):
            return meta["repo"]
        if meta.get("watchlist"):
            return meta["watchlist"]
        return item.author or "unknown"

    def merge_cross_source_duplicates(self, items: List[ContentItem]) -> List[ContentItem]:
        """Merge items that point to the same URL from different sources.

        This is a stable stage helper for integrations such as MCP.

        Keeps the item with the richest content and combines metadata.

        Args:
            items: Items to deduplicate

        Returns:
            List[ContentItem]: Deduplicated items
        """
        # Group by normalized URL
        url_groups: Dict[str, List[ContentItem]] = {}
        for item in items:
            key = normalize_url(str(item.url))
            url_groups.setdefault(key, []).append(item)

        merged = []
        for key, group in url_groups.items():
            if len(group) == 1:
                merged.append(group[0])
                continue

            # Pick the item with the richest content as primary
            primary = max(group, key=lambda x: len(x.content or ""))

            # Merge metadata and source info from other items
            all_sources = set()
            for item in group:
                all_sources.add(item.source_type.value)
                # Merge metadata (engagement, discussion, etc.)
                for mk, mv in item.metadata.items():
                    if mk not in primary.metadata or not primary.metadata[mk]:
                        primary.metadata[mk] = mv

                # Append content (e.g., comments from another source)
                if item is not primary and item.content:
                    if primary.content and item.content not in primary.content:
                        primary.content = (primary.content or "") + f"\n\n--- From {item.source_type.value} ---\n" + item.content

            primary.metadata["merged_sources"] = list(all_sources)
            merged.append(primary)

        return merged

    async def merge_topic_duplicates(self, items: List[ContentItem]) -> List[ContentItem]:
        """Merge high-confidence current-run duplicates using AI event deduplication.

        This is a stable stage helper for integrations such as MCP.

        Candidate items are grouped into bounded category/time batches. The AI
        distinguishes identical events from follow-ups and related topics.
        Content from duplicates is merged into the primary representative.

        Falls back to returning items unchanged if the AI call fails.
        """
        if len(items) <= 1:
            return items
        config = self._dedup_config()
        if not config.enabled:
            return items
        try:
            ai_client = create_ai_client(self.config.ai)
            result = await self._make_deduplicator(ai_client).deduplicate_current(items)
            self._last_dedup_audit["current"] = result["audit"]
            would_remove = len(result["audit"].get("would_remove_ids", []))
            if would_remove:
                action = "would remove" if config.mode == "audit" else "removed"
                self.console.print(f"🧹 Current-run dedup {action} {would_remove} duplicates")
            if result["audit"].get("errors"):
                self.console.print(
                    "[yellow]  dedup completed with pass-through errors; "
                    "affected items were retained[/yellow]"
                )
            return result["items"]
        except Exception as e:
            self.console.print(f"[yellow]  dedup: AI call failed ({e}), skipping[/yellow]")
            return items

    async def _expand_twitter_discussion(self, items: List[ContentItem]) -> None:
        """Second-stage: fetch reply text for important Twitter items and re-analyze.

        Only runs when sources.twitter.fetch_reply_text is True.
        Bounded by max_tweets_to_expand to control cost.
        """
        tw_cfg = self.config.sources.twitter
        if not tw_cfg or not tw_cfg.enabled or not tw_cfg.fetch_reply_text:
            return

        from .models import SourceType

        twitter_items = [
            item for item in items
            if item.source_type == SourceType.TWITTER
        ][:tw_cfg.max_tweets_to_expand]

        if not twitter_items:
            return

        self.console.print(
            f"💬 Fetching reply text for {len(twitter_items)} Twitter items..."
        )

        async with httpx.AsyncClient(timeout=30.0) as client:
            scraper = TwitterScraper(tw_cfg, client)
            expanded = []
            for item in twitter_items:
                try:
                    reply_lines = await scraper.fetch_replies_for_item(item)
                    if TwitterScraper.append_discussion_content(item, reply_lines):
                        expanded.append(item)
                        self.console.print(
                            f"   💬 {len(reply_lines)} replies added to: {item.title[:60]}"
                        )
                except Exception as exc:
                    self.console.print(
                        f"   [yellow]⚠️  Reply fetch failed for {item.id}: {exc}[/yellow]"
                    )

        if not expanded:
            return

        self.console.print(
            f"   Re-analyzing {len(expanded)} Twitter items with reply context...\n"
        )
        ai_client = create_ai_client(self.config.ai)
        analyzer = ContentAnalyzer(ai_client)
        await analyzer.analyze_batch(expanded)

    async def _enrich_important_items(self, items: List[ContentItem]) -> None:
        """Enrich items with background knowledge (2nd AI pass).

        For each item that passed the score threshold, call AI to generate
        background knowledge based on the item's actual content.

        Args:
            items: Important items to enrich (modified in-place)
        """
        if not items:
            return

        self.console.print("📚 Enriching with background knowledge...")
        ai_client = create_ai_client(self.config.ai)
        enricher = ContentEnricher(ai_client)
        await enricher.enrich_batch(items)
        self.console.print(f"   Enriched {len(items)} items\n")

    async def _classify_important_items(self, items: List[ContentItem]) -> None:
        """Classify selected items into stable briefing categories.

        Classification is best-effort. If the model call fails or returns
        invalid data, the Markdown renderer falls back to deterministic rules.
        """
        if not items:
            return

        self.console.print("🗂️  Classifying selected items...")
        ai_client = create_ai_client(self.config.ai)
        classifier = ContentClassifier(ai_client)
        await classifier.classify_batch(items)
        classified = sum(1 for item in items if item.metadata.get("ai_category"))
        self.console.print(f"   Classified {classified}/{len(items)} items\n")

    async def _analyze_content(self, items: List[ContentItem]) -> List[ContentItem]:
        """Analyze content items with AI.

        Args:
            items: Items to analyze

        Returns:
            List[ContentItem]: Analyzed items
        """
        self.console.print("🤖 Analyzing content with AI...")

        ai_client = create_ai_client(self.config.ai)
        analyzer = ContentAnalyzer(ai_client)

        return await analyzer.analyze_batch(items)

    async def _generate_summary(
        self,
        items: List[ContentItem],
        date: str,
        total_fetched: int,
        language: str = "en",
    ) -> str:
        """Generate daily summary.

        Args:
            items: Important items to include (already enriched with background/related)
            date: Date string
            total_fetched: Total items fetched
            language: Output language ("en" or "zh")

        Returns:
            str: Markdown summary
        """
        self.console.print("📝 Generating daily summary...")

        summarizer = DailySummarizer()

        return await summarizer.generate_summary(items, date, total_fetched, language=language)

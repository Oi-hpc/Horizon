"""Conservative current-run and historical news deduplication."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from .client import AIClient
from .prompts import (
    HISTORICAL_DEDUP_SYSTEM,
    HISTORICAL_DEDUP_USER,
    TOPIC_DEDUP_SYSTEM,
    TOPIC_DEDUP_USER,
)
from .utils import parse_json_response
from ..models import ContentItem, DedupConfig


_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+#/-]*|[\u3400-\u9fff]+")
_TRACKING_QUERY_KEYS = {
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "ref_src",
    "source",
}


def normalize_url(url: str) -> str:
    """Normalize a URL for deterministic duplicate detection."""
    from urllib.parse import parse_qsl, urlencode, urlparse

    parsed = urlparse(str(url))
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]

    query = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered.startswith("utm_") or lowered in _TRACKING_QUERY_KEYS:
            continue
        query.append((key, value))

    path = parsed.path.rstrip("/") or "/"
    normalized_query = urlencode(sorted(query))
    return f"{host}{path}{('?' + normalized_query) if normalized_query else ''}"


def _tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for token in _WORD_RE.findall(text or ""):
        token = token.lower()
        if any("\u3400" <= char <= "\u9fff" for char in token):
            if len(token) > 1:
                tokens.add(token)
                tokens.update(token[index : index + 2] for index in range(len(token) - 1))
        elif len(token) > 1:
            tokens.add(token)
    return tokens


def _category(item: ContentItem, resolver: Callable[[ContentItem], str]) -> str:
    try:
        return resolver(item)
    except Exception:
        return item.source_type.value


def _item_excerpt(item: ContentItem, limit: int = 1000) -> str:
    content = (item.content or "").replace("\x00", " ").strip()
    if "--- Top Comments ---" in content:
        content = content.split("--- Top Comments ---", 1)[0]
    return content[:limit]


def _format_current_item(index: int, item: ContentItem, resolver: Callable[[ContentItem], str]) -> str:
    tags = ", ".join(item.ai_tags) if item.ai_tags else "—"
    meta = item.metadata or {}
    entities = meta.get("entities") or meta.get("mentioned_entities") or meta.get("product") or meta.get("policy") or "—"
    return (
        f"[{index}] score={item.ai_score or 0:.1f} category={_category(item, resolver)} "
        f"published={item.published_at.isoformat()} source={item.source_type.value}\n"
        f"Title: {item.title}\nURL: {item.url}\nTags: {tags}\n"
        f"Entities/products/policies: {entities}\n"
        f"Summary: {item.ai_summary or '—'}\nContent: {_item_excerpt(item)}"
    )


def _format_history_item(index: int, event: dict[str, Any]) -> str:
    return (
        f"[{index}] group_id={event.get('group_id', '')} "
        f"category={event.get('category', 'other')} "
        f"last_seen={event.get('last_seen', '')}\n"
        f"Event key: {event.get('event_key', '')}\n"
        f"Title: {event.get('title', '')}\n"
        f"Summary: {event.get('summary', '')}\n"
        f"Latest facts: {event.get('latest_facts', '')}\n"
        f"Content: {event.get('content_excerpt', '')}"
    )


def _confidence(value: Any) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


class NewsDeduplicator:
    """Apply deterministic candidate generation followed by AI judgments."""

    def __init__(
        self,
        client: AIClient,
        config: DedupConfig,
        category_resolver: Callable[[ContentItem], str],
    ) -> None:
        self.client = client
        self.config = config
        self.category_resolver = category_resolver

    async def _complete(self, system: str, user: str) -> str:
        """Use deterministic sampling, with compatibility for simple test clients."""
        try:
            return await self.client.complete(
                system=system,
                user=user,
                temperature=0.0,
            )
        except TypeError as exc:
            if "temperature" not in str(exc):
                raise
            return await self.client.complete(system=system, user=user)

    def _batches(self, items: list[ContentItem]) -> Iterable[list[tuple[int, ContentItem]]]:
        """Group likely candidates by coarse category and publication window."""
        grouped: dict[str, list[tuple[int, ContentItem]]] = defaultdict(list)
        for index, item in enumerate(items):
            grouped[_category(item, self.category_resolver)].append((index, item))

        overlap = min(5, max(0, self.config.max_ai_batch // 5))
        window = timedelta(hours=self.config.candidate_window_hours)
        for category_items in grouped.values():
            # Preserve the caller's ordering so indices remain stable. The main
            # pipeline passes score-descending items; MCP callers retain their
            # input order, which also makes recorded AI decisions reproducible.
            ordered = category_items
            window_items: list[tuple[int, ContentItem]] = []
            anchor = None
            for pair in ordered:
                if anchor is None:
                    anchor = pair[1].published_at
                try:
                    within_window = abs(pair[1].published_at - anchor) <= window
                except TypeError:
                    within_window = True
                if window_items and not within_window:
                    yield from self._split_batch(window_items, overlap)
                    window_items = []
                    anchor = pair[1].published_at
                window_items.append(pair)
            if window_items:
                yield from self._split_batch(window_items, overlap)

    def _split_batch(
        self,
        pairs: list[tuple[int, ContentItem]],
        overlap: int,
    ) -> Iterable[list[tuple[int, ContentItem]]]:
        """Split a candidate window while retaining a small boundary overlap."""
        if len(pairs) <= self.config.max_ai_batch:
            yield pairs
            return
        start = 0
        step = max(1, self.config.max_ai_batch - overlap)
        while start < len(pairs):
            yield pairs[start : start + self.config.max_ai_batch]
            if start + self.config.max_ai_batch >= len(pairs):
                break
            start += step

    @staticmethod
    def _union_find(size: int):
        parent = list(range(size))

        def find(index: int) -> int:
            while parent[index] != index:
                parent[index] = parent[parent[index]]
                index = parent[index]
            return index

        def union(left: int, right: int) -> None:
            root_left, root_right = find(left), find(right)
            if root_left != root_right:
                parent[root_right] = root_left

        return find, union

    async def deduplicate_current(self, items: list[ContentItem]) -> dict[str, Any]:
        """Deduplicate current-run items and return items plus an audit record."""
        audit: dict[str, Any] = {
            "mode": self.config.mode,
            "input_count": len(items),
            "candidate_batches": 0,
            "ai_decisions": [],
            "groups": [],
            "removed_ids": [],
            "would_remove_ids": [],
        }
        if not self.config.enabled or len(items) <= 1:
            audit["output_count"] = len(items)
            return {"items": items, "audit": audit}

        find, union = self._union_find(len(items))
        group_members: dict[str, list[int]] = defaultdict(list)
        decisions_by_index: dict[int, dict[str, Any]] = {}

        for batch in self._batches(items):
            audit["candidate_batches"] += 1
            local_to_global = {local: global_index for local, (global_index, _) in enumerate(batch)}
            try:
                response = await self._complete(
                    TOPIC_DEDUP_SYSTEM,
                    TOPIC_DEDUP_USER.format(
                        items="\n\n".join(
                            _format_current_item(local, item, self.category_resolver)
                            for local, (_, item) in enumerate(batch)
                        )
                    ),
                )
                result = parse_json_response(response)
            except Exception as exc:
                audit.setdefault("errors", []).append(str(exc))
                continue

            if not isinstance(result, dict):
                audit.setdefault("errors", []).append("AI response was not a JSON object")
                continue

            decisions = result.get("decisions")
            if isinstance(decisions, list):
                for raw in decisions:
                    if not isinstance(raw, dict):
                        continue
                    local_index = raw.get("index")
                    if not isinstance(local_index, int) or local_index not in local_to_global:
                        continue
                    global_index = local_to_global[local_index]
                    decision = {
                        "index": global_index,
                        "group_id": str(raw.get("group_id") or f"single:{global_index}"),
                        "event_key": str(raw.get("event_key") or ""),
                        "relation": str(raw.get("relation") or "unrelated"),
                        "confidence": _confidence(raw.get("confidence")),
                        "reason": str(raw.get("reason") or ""),
                    }
                    decisions_by_index[global_index] = decision
                    audit["ai_decisions"].append(decision)
                    if decision["relation"] in {"primary", "same_event"}:
                        group_members[decision["group_id"]].append(global_index)
                continue

            # Backward-compatible parsing for integrations or older recorded AI
            # responses that still return {"duplicates": [[primary, duplicate]]}.
            duplicate_groups = result.get("duplicates", [])
            if isinstance(duplicate_groups, list):
                for raw_group in duplicate_groups:
                    if not isinstance(raw_group, list) or len(raw_group) < 2:
                        continue
                    global_group = [
                        local_to_global[index]
                        for index in raw_group
                        if isinstance(index, int) and index in local_to_global
                    ]
                    if len(global_group) < 2:
                        continue
                    group_id = f"legacy:{global_group[0]}"
                    group_members[group_id].extend(global_group)
                    for index in global_group:
                        decision = {
                            "index": index,
                            "group_id": group_id,
                            "event_key": "",
                            "relation": "primary" if index == global_group[0] else "same_event",
                            "confidence": 1.0,
                            "reason": "Legacy duplicate response",
                        }
                        decisions_by_index[index] = decision
                        audit["ai_decisions"].append(decision)

        for members in group_members.values():
            unique_members = sorted(set(members))
            if len(unique_members) < 2:
                continue
            primary = next(
                (index for index in unique_members if decisions_by_index.get(index, {}).get("relation") == "primary"),
                max(
                    unique_members,
                    key=lambda index: (items[index].ai_score or 0, len(items[index].content or "")),
                ),
            )
            for index in unique_members:
                if index != primary:
                    decision = decisions_by_index.get(index, {})
                    if (
                        decision.get("relation") == "same_event"
                        and decision.get("confidence", 0.0) >= self.config.min_confidence
                    ):
                        union(primary, index)

        components: dict[int, list[int]] = defaultdict(list)
        for index in range(len(items)):
            components[find(index)].append(index)

        drop_indices: set[int] = set()
        for component in components.values():
            if len(component) < 2:
                continue
            primary_index = next(
                (
                    index
                    for index in component
                    if decisions_by_index.get(index, {}).get("relation") == "primary"
                ),
                max(
                    component,
                    key=lambda index: (items[index].ai_score or 0, len(items[index].content or "")),
                ),
            )
            primary_item = items[primary_index]
            decision = decisions_by_index.get(primary_index, {})
            event_key = str(decision.get("event_key") or primary_item.title)
            group_id = "event:" + hashlib.sha1(event_key.lower().encode("utf-8")).hexdigest()[:16]
            confidence = max(
                _confidence(decisions_by_index.get(index, {}).get("confidence"))
                for index in component
            )
            primary_item.metadata["dedup_group"] = group_id
            primary_item.metadata["event_key"] = event_key
            primary_item.metadata["dedup_relation"] = "primary"
            primary_item.metadata["dedup_confidence"] = confidence
            primary_item.metadata["dedup_merged_items"] = [
                items[index].id for index in component if index != primary_index
            ]

            merged_sources = set(primary_item.metadata.get("merged_sources") or [])
            merged_urls = set(primary_item.metadata.get("merged_urls") or [])
            for index in component:
                if index == primary_index:
                    continue
                duplicate = items[index]
                merged_sources.add(duplicate.source_type.value)
                merged_urls.add(str(duplicate.url))
                if duplicate.content and duplicate.content not in (primary_item.content or ""):
                    label = duplicate.source_type.value
                    primary_item.content = (primary_item.content or "") + f"\n\n--- From {label} ---\n" + duplicate.content
                duplicate.metadata["dedup_group"] = group_id
                duplicate.metadata["event_key"] = event_key
                duplicate.metadata["dedup_relation"] = "same_event"
                duplicate.metadata["dedup_confidence"] = _confidence(
                    decisions_by_index.get(index, {}).get("confidence")
                )
                drop_indices.add(index)
            if merged_sources:
                merged_sources.add(primary_item.source_type.value)
                primary_item.metadata["merged_sources"] = sorted(merged_sources)
            if merged_urls:
                merged_urls.add(str(primary_item.url))
                primary_item.metadata["merged_urls"] = sorted(merged_urls)
            audit["groups"].append(
                {
                    "primary_id": primary_item.id,
                    "member_ids": [items[index].id for index in component],
                    "event_key": event_key,
                    "confidence": confidence,
                }
            )

        audit["would_remove_ids"] = [items[index].id for index in sorted(drop_indices)]
        if self.config.mode == "enforce":
            audit["removed_ids"] = list(audit["would_remove_ids"])
            output = [item for index, item in enumerate(items) if index not in drop_indices]
        else:
            output = items
        audit["output_count"] = len(output)
        return {"items": output, "audit": audit}

    def _history_candidates(
        self,
        items: list[ContentItem],
        history_events: list[dict[str, Any]],
    ) -> list[tuple[list[tuple[int, ContentItem]], list[tuple[int, dict[str, Any]]]]]:
        """Build bounded current/history batches using category and token overlap."""
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=self.config.history_days)
        valid_history = []
        for index, event in enumerate(history_events):
            try:
                last_seen = datetime.fromisoformat(str(event.get("last_seen")))
                if last_seen.tzinfo is None:
                    last_seen = last_seen.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
            if last_seen >= cutoff:
                valid_history.append((index, event))

        batches = []
        grouped_current: dict[str, list[tuple[int, ContentItem]]] = defaultdict(list)
        for index, item in enumerate(items):
            grouped_current[_category(item, self.category_resolver)].append((index, item))

        for category, current in grouped_current.items():
            category_history = [
                pair for pair in valid_history if pair[1].get("category") == category
            ]
            if not category_history:
                continue
            for current_chunk in self._chunk_pairs(current):
                current_tokens = set()
                for _, item in current_chunk:
                    current_tokens |= _tokens(f"{item.title} {item.ai_summary or ''}")
                ranked_history = sorted(
                    category_history,
                    key=lambda pair: len(
                        current_tokens
                        & _tokens(
                            f"{pair[1].get('title', '')} {pair[1].get('summary', '')} "
                            f"{pair[1].get('event_key', '')}"
                        )
                    ),
                    reverse=True,
                )
                selected = ranked_history[: self.config.max_ai_batch]
                if selected:
                    batches.append((current_chunk, selected))
        return batches

    def _chunk_pairs(self, pairs: list[tuple[int, Any]]) -> Iterable[list[tuple[int, Any]]]:
        for start in range(0, len(pairs), self.config.max_ai_batch):
            yield pairs[start : start + self.config.max_ai_batch]

    async def deduplicate_against_history(
        self,
        items: list[ContentItem],
        history: dict[str, Any],
    ) -> dict[str, Any]:
        """Suppress high-confidence repeats from the configured history window."""
        events = history.get("events", []) if isinstance(history, dict) else []
        audit: dict[str, Any] = {
            "mode": self.config.mode,
            "input_count": len(items),
            "matches": [],
            "would_remove_ids": [],
            "removed_ids": [],
        }
        if not self.config.enabled or not items or not events:
            audit["output_count"] = len(items)
            return {"items": items, "audit": audit}

        suppress: set[int] = set()
        for current_batch, history_batch in self._history_candidates(items, events):
            current_text = "\n\n".join(
                _format_current_item(local, item, self.category_resolver)
                for local, (_, item) in enumerate(current_batch)
            )
            history_text = "\n\n".join(
                _format_history_item(local, event)
                for local, (_, event) in enumerate(history_batch)
            )
            try:
                response = await self._complete(
                    HISTORICAL_DEDUP_SYSTEM,
                    HISTORICAL_DEDUP_USER.format(
                        current_items=current_text,
                        history_items=history_text,
                    ),
                )
                result = parse_json_response(response)
            except Exception as exc:
                audit.setdefault("errors", []).append(str(exc))
                continue
            if not isinstance(result, dict) or not isinstance(result.get("matches"), list):
                audit.setdefault("errors", []).append("AI history response was invalid")
                continue

            for raw in result["matches"]:
                if not isinstance(raw, dict):
                    continue
                local_current = raw.get("current_index")
                local_history = raw.get("historical_index")
                if not isinstance(local_current, int) or not 0 <= local_current < len(current_batch):
                    continue
                if not isinstance(local_history, int) or not 0 <= local_history < len(history_batch):
                    continue
                current_index, current_item = current_batch[local_current]
                history_index, history_event = history_batch[local_history]
                relation = str(raw.get("relation") or "unrelated")
                confidence = _confidence(raw.get("confidence"))
                material_update = bool(raw.get("material_update"))
                match = {
                    "current_id": current_item.id,
                    "history_group_id": history_event.get("group_id"),
                    "relation": relation,
                    "material_update": material_update,
                    "confidence": confidence,
                    "reason": str(raw.get("reason") or ""),
                }
                audit["matches"].append(match)
                if relation == "old_repeat" and not material_update and confidence >= self.config.min_confidence:
                    suppress.add(current_index)
                    current_item.metadata["historical_match"] = history_event.get("group_id")
                    current_item.metadata["dedup_relation"] = "old_repeat"
                    current_item.metadata["dedup_confidence"] = confidence
                elif relation == "follow_up" or material_update:
                    current_item.metadata["historical_match"] = history_event.get("group_id")
                    current_item.metadata["dedup_relation"] = "follow_up"
                    current_item.metadata["dedup_group"] = history_event.get("group_id")
                    current_item.metadata["event_key"] = history_event.get("event_key", "")

        audit["would_remove_ids"] = [items[index].id for index in sorted(suppress)]
        if self.config.mode == "enforce":
            audit["removed_ids"] = list(audit["would_remove_ids"])
            output = [item for index, item in enumerate(items) if index not in suppress]
        else:
            output = items
        audit["output_count"] = len(output)
        return {"items": output, "audit": audit}

    def update_history(
        self,
        history: dict[str, Any],
        items: list[ContentItem],
    ) -> dict[str, Any]:
        """Add emitted representatives and prune records outside the history window."""
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=self.config.history_days)
        events = history.get("events", []) if isinstance(history, dict) else []
        kept: dict[str, dict[str, Any]] = {}
        for event in events:
            group_id = str(event.get("group_id") or "")
            try:
                last_seen = datetime.fromisoformat(str(event.get("last_seen")))
                if last_seen.tzinfo is None:
                    last_seen = last_seen.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
            if group_id and last_seen >= cutoff:
                kept[group_id] = event

        for item in items:
            event_key = str(item.metadata.get("event_key") or item.title)
            group_id = str(item.metadata.get("dedup_group") or "")
            if not group_id:
                group_id = "event:" + hashlib.sha1(event_key.lower().encode("utf-8")).hexdigest()[:16]
            category = _category(item, self.category_resolver)
            record = kept.get(group_id)
            if record is None:
                record = {
                    "group_id": group_id,
                    "event_key": event_key,
                    "category": category,
                    "first_seen": now.isoformat(),
                    "source_urls": [],
                    "latest_facts": "",
                }
            record.update(
                {
                    "title": item.title,
                    "summary": item.ai_summary or item.title,
                    "content_excerpt": _item_excerpt(item, 1000),
                    "latest_facts": item.ai_reason or item.ai_summary or item.title,
                    "category": category,
                    "last_seen": now.isoformat(),
                }
            )
            urls = set(record.get("source_urls") or [])
            urls.add(str(item.url))
            record["source_urls"] = sorted(urls)[-20:]
            kept[group_id] = record

        return {"version": 1, "events": list(kept.values())}

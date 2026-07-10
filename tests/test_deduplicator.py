from datetime import datetime, timedelta, timezone

import asyncio

from src.ai.deduplicator import NewsDeduplicator, normalize_url
from src.models import (
    AIConfig,
    AIProvider,
    Config,
    ContentItem,
    DedupConfig,
    FilteringConfig,
    SourceType,
    SourcesConfig,
)
from src.orchestrator import HorizonOrchestrator
from src.storage.manager import StorageManager


class FakeDedupClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.temperatures = []

    async def complete(self, system, user, temperature=None, max_tokens=None):
        self.temperatures.append(temperature)
        return self.responses.pop(0)


def _item(item_id: str, title: str, score: float = 8.0) -> ContentItem:
    item = ContentItem(
        id=item_id,
        source_type=SourceType.RSS,
        title=title,
        url=f"https://example.com/{item_id}",
        content=f"Full content for {title}.",
        published_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        metadata={"category": "ai-tools", "feed_name": "test"},
    )
    item.ai_score = score
    item.ai_summary = f"Summary: {title}"
    item.ai_tags = ["AI"]
    return item


def _deduplicator(client, mode="enforce"):
    return NewsDeduplicator(
        client=client,
        config=DedupConfig(mode=mode, min_confidence=0.9),
        category_resolver=lambda item: "ai",
    )


def test_normalize_url_removes_tracking_parameters():
    assert normalize_url(
        "https://www.example.com/story/?utm_source=rss&ref=home&id=42#comments"
    ) == "example.com/story?id=42"


def test_current_dedup_merges_same_event_and_uses_zero_temperature():
    client = FakeDedupClient(
        [
            '{"decisions": ['
            '{"index": 0, "group_id": "g1", "event_key": "model x release", '
            '"relation": "primary", "confidence": 0.99, "reason": "same release"},'
            '{"index": 1, "group_id": "g1", "event_key": "model x release", '
            '"relation": "same_event", "confidence": 0.96, "reason": "same release"},'
            '{"index": 2, "group_id": "g2", "event_key": "model y release", '
            '"relation": "primary", "confidence": 0.99, "reason": "different model"}'
            ']}'
        ]
    )
    items = [
        _item("one", "Model X launches"),
        _item("two", "Model X is now available"),
        _item("three", "Model Y launches"),
    ]

    result = asyncio.run(_deduplicator(client).deduplicate_current(items))

    assert [item.id for item in result["items"]] == ["one", "three"]
    assert result["audit"]["removed_ids"] == ["two"]
    assert result["items"][0].metadata["dedup_relation"] == "primary"
    assert client.temperatures == [0.0]


def test_follow_up_and_low_confidence_items_are_retained():
    client = FakeDedupClient(
        [
            '{"decisions": ['
            '{"index": 0, "group_id": "g1", "event_key": "release", '
            '"relation": "primary", "confidence": 0.99, "reason": "initial"},'
            '{"index": 1, "group_id": "g1", "event_key": "release", '
            '"relation": "follow_up", "confidence": 0.99, "reason": "new result"},'
            '{"index": 2, "group_id": "g2", "event_key": "uncertain", '
            '"relation": "same_event", "confidence": 0.70, "reason": "uncertain"}'
            ']}'
        ]
    )
    result = asyncio.run(
        _deduplicator(client).deduplicate_current(
            [_item("one", "Release"), _item("two", "Release update"), _item("three", "Maybe same")]
        )
    )

    assert len(result["items"]) == 3
    assert result["audit"]["would_remove_ids"] == []


def test_audit_mode_records_but_does_not_drop_duplicates():
    client = FakeDedupClient(
        ['{"decisions": ['
         '{"index": 0, "group_id": "g1", "event_key": "event", "relation": "primary", "confidence": 1.0},'
         '{"index": 1, "group_id": "g1", "event_key": "event", "relation": "same_event", "confidence": 0.95}'
         ']}']
    )
    result = asyncio.run(
        _deduplicator(client, mode="audit").deduplicate_current(
            [_item("one", "Event"), _item("two", "Event copy")]
        )
    )

    assert len(result["items"]) == 2
    assert result["audit"]["would_remove_ids"] == ["two"]
    assert result["audit"]["removed_ids"] == []


def test_history_dedup_suppresses_old_repeat_but_keeps_follow_up():
    client = FakeDedupClient(
        [
            '{"matches": ['
            '{"current_index": 0, "historical_index": 0, "relation": "old_repeat", '
            '"material_update": false, "confidence": 0.98, "reason": "already reported"},'
            '{"current_index": 1, "historical_index": 0, "relation": "follow_up", '
            '"material_update": true, "confidence": 0.97, "reason": "new result"}'
            ']}'
        ]
    )
    history = {
        "version": 1,
        "events": [
            {
                "group_id": "event:old",
                "event_key": "Model X release",
                "category": "ai",
                "last_seen": datetime.now(timezone.utc).isoformat(),
                "title": "Model X release",
                "summary": "Model X release summary",
                "latest_facts": "released",
                "content_excerpt": "Model X was released.",
            }
        ],
    }
    items = [_item("repeat", "Model X release"), _item("update", "Model X release results")]

    result = asyncio.run(_deduplicator(client).deduplicate_against_history(items, history))

    assert [item.id for item in result["items"]] == ["update"]
    assert result["audit"]["removed_ids"] == ["repeat"]
    assert result["items"][0].metadata["dedup_relation"] == "follow_up"


def test_category_limits_are_applied_after_dedup_candidates():
    config = Config(
        ai=AIConfig(provider=AIProvider.OPENAI, model="test", api_key_env="TEST_KEY"),
        sources=SourcesConfig(),
        filtering=FilteringConfig(
            ai_score_threshold=7.0,
            category_limits={"ai": 2},
        ),
        dedup=DedupConfig(mode="enforce"),
    )
    orchestrator = HorizonOrchestrator(config, storage=object())
    items = [_item("one", "A", 9), _item("three", "C", 8), _item("four", "D", 7.5)]

    eligible = orchestrator._score_filter_items(items)
    selected = orchestrator._apply_category_limits(eligible[:1] + eligible[1:])

    assert len(selected) == 2


def test_storage_round_trips_history_and_audit(tmp_path):
    storage = StorageManager(data_dir=tmp_path / "data")
    history = {"version": 1, "events": [{"group_id": "event:1"}]}

    history_path = storage.save_dedup_history(history)
    audit_path = storage.save_dedup_audit("2026-07-10", {"mode": "audit"})

    assert history_path.exists()
    assert audit_path.exists()
    assert storage.load_dedup_history() == history

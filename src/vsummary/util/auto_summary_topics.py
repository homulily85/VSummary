"""Read and append effective-dated topic decisions for automatic summaries."""

from datetime import UTC, datetime

from vsummary.model.channel import AutoSummaryTopicPolicy
from vsummary.util.holodex import DEFAULT_IGNORED_TOPICS

# Topics that every server ignores until it decides otherwise.
_DEFAULT_TOPICS = {topic.casefold(): topic for topic in DEFAULT_IGNORED_TOPICS}


def normalize_topic_id(topic_id: str) -> tuple[str, str]:
    """Normalize the display ID and lookup key of a Holodex topic.

    Args:
        topic_id: User-supplied topic ID.

    Returns:
        Pair containing the trimmed display ID and its case-folded lookup key.

    Raises:
        ValueError: If the topic ID is blank.
    """
    display = topic_id.strip()
    if not display:
        raise ValueError("Topic ID cannot be empty.")
    return display, display.casefold()


async def policy_ignores_video(
    guild_id: int,
    topic_id: str | None,
    published_at: datetime,
) -> bool:
    """Resolve a server's topic policy at the time a video was published.

    Args:
        guild_id: Discord server whose decisions apply.
        topic_id: Holodex topic ID, or ``None`` if unknown.
        published_at: Timezone-aware video publication time when a topic is supplied.

    Returns:
        Whether the last decision strictly before publication was to ignore the topic.
            Without one, built-in topics are ignored. Unknown topics never are.

    Raises:
        ValueError: If a supplied topic is blank or its publication time lacks a
            timezone.
        pymongo.errors.PyMongoError: If MongoDB cannot read the policy.
    """
    if topic_id is None:
        return False
    if published_at.tzinfo is None:
        raise ValueError("published_at must be timezone-aware")
    _, topic_key = normalize_topic_id(topic_id)
    policy = await (
        AutoSummaryTopicPolicy.find(
            {
                "guild_id": guild_id,
                "topic_key": topic_key,
                "effective_at": {"$lt": published_at},
            }
        )
        .sort("-effective_at")
        .first_or_none()
    )
    return policy.ignored if policy is not None else topic_key in _DEFAULT_TOPICS


async def get_ignored_auto_summary_topics(guild_id: int) -> list[str]:
    """List the topics that a server currently ignores, including built-in ones.

    Args:
        guild_id: Discord server whose decisions apply.

    Returns:
        Display IDs sorted by display ID.

    Raises:
        pymongo.errors.PyMongoError: If MongoDB cannot aggregate the policy history.
    """
    decisions = await AutoSummaryTopicPolicy.aggregate(
        [
            {"$match": {"guild_id": guild_id}},
            {"$sort": {"topic_key": -1, "effective_at": -1}},
            {
                "$group": {
                    "_id": "$topic_key",
                    "topic_id": {"$first": "$topic_id"},
                    "ignored": {"$first": "$ignored"},
                }
            },
        ]
    ).to_list()
    topics = dict(_DEFAULT_TOPICS)
    for decision in decisions:
        topics.pop(decision["_id"], None)
        if decision["ignored"]:
            topics[decision["_id"]] = decision["topic_id"]
    return sorted(topics.values())


async def set_auto_summary_topic_policy(
    guild_id: int,
    topic_id: str,
    *,
    ignored: bool,
    effective_at: datetime | None = None,
) -> tuple[bool, AutoSummaryTopicPolicy | None]:
    """Append an allow or ignore decision when it changes the current state.

    Args:
        guild_id: Discord server that made the decision.
        topic_id: Holodex topic ID to update.
        ignored: Whether to ignore the topic.
        effective_at: Timezone-aware activation time. Defaults to the current UTC time.

    Returns:
        Pair containing whether a record was inserted and the new or existing record.
            The record is ``None`` when a topic with no history stays unchanged.

    Raises:
        ValueError: If the topic is blank or the activation time lacks a timezone.
        pymongo.errors.PyMongoError: If MongoDB cannot read or insert the policy.
    """
    display, topic_key = normalize_topic_id(topic_id)
    effective_at = effective_at or datetime.now(UTC)
    if effective_at.tzinfo is None:
        raise ValueError("effective_at must be timezone-aware")
    effective_at = effective_at.astimezone(UTC)
    current = await (
        AutoSummaryTopicPolicy.find({"guild_id": guild_id, "topic_key": topic_key})
        .sort("-effective_at")
        .first_or_none()
    )
    currently_ignored = (
        current.ignored if current is not None else topic_key in _DEFAULT_TOPICS
    )
    if currently_ignored is ignored:
        return False, current
    policy = AutoSummaryTopicPolicy(
        guild_id=guild_id,
        topic_id=display,
        topic_key=topic_key,
        ignored=ignored,
        effective_at=effective_at,
    )
    await policy.insert()
    return True, policy

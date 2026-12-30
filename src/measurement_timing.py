"""Publication-time checkpoints and backwards-compatible SQLite migration."""
from __future__ import annotations

import json

HORIZONS = (1, 3, 24)
TOLERANCE_SECONDS = 600
DATA_VERSION = 2


def publication_timestamp(post: dict) -> int | None:
    try:
        stamp = int(post.get("timestamp") or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    return stamp if stamp > 0 else None


def checkpoint_clause(hours: int) -> str:
    """Only train on measurements taken near the publication-age checkpoint."""
    if hours not in HORIZONS:
        raise ValueError("Unsupported checkpoint")
    seconds = hours * 3600
    return (
        f"published_at > 0 AND completed_{hours}h=1 "
        f"AND measured_at_{hours}h BETWEEN published_at+{seconds} "
        f"AND published_at+{seconds + TOLERANCE_SECONDS}"
    )


def migrate_measurements(db) -> None:
    """Keep historical data, backfill unambiguous dates and add nullable reach fields."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(observations)")}
    additions = {"published_at": "INTEGER"}
    for hours in HORIZONS:
        additions.update({
            f"score_at_{hours}h": "REAL",
            **{f"{metric}_at_{hours}h": "INTEGER" for metric in (
                "views", "likes", "comments", "reposts",
                "reach_total", "reach_subscribers", "reach_non_subscribers",
            )},
            f"measured_at_{hours}h": "INTEGER",
            f"completed_{hours}h": "INTEGER NOT NULL DEFAULT 0",
            f"missed_{hours}h": "INTEGER NOT NULL DEFAULT 0",
            f"notified_{hours}h": "INTEGER NOT NULL DEFAULT 0",
        })
    for name, definition in additions.items():
        if name not in columns:
            db.execute(f"ALTER TABLE observations ADD COLUMN {name} {definition}")
    for observation_id, raw in db.execute(
        "SELECT observation_id,member_posts_json FROM observations WHERE published_at IS NULL"
    ).fetchall():
        try:
            posts = json.loads(raw or "[]")
            if len(posts) != 1 or not isinstance(posts[0], dict):
                continue
            post = posts[0].get("post", posts[0])
            stamp = publication_timestamp(post)
        except (ValueError, TypeError, AttributeError):
            continue
        if stamp:
            db.execute("UPDATE observations SET published_at=? WHERE observation_id=?", (stamp, observation_id))
    # Historical posts outside the window cannot acquire a valid checkpoint.
    # Mark them in bulk to avoid repeated API calls and log entries on startup.
    for hours in HORIZONS:
        db.execute(
            f"UPDATE observations SET missed_{hours}h=1 WHERE published_at > 0 "
            f"AND completed_{hours}h=0 AND missed_{hours}h=0 "
            f"AND published_at+{hours*3600+TOLERANCE_SECONDS} < CAST(strftime('%s','now') AS INTEGER)"
        )


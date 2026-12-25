"""Idempotent loader for the structured security learning curriculum seed data."""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from curator_robot.db.models import CurriculumTopic, TopicStatus


def seed_curriculum(session: Session, seed_path: Path) -> int:
    """Insert missing curriculum topics by day_number without overwriting existing records.

    Returns the number of newly inserted topics.
    """
    raw_items = json.loads(seed_path.read_text(encoding="utf-8"))
    existing_days = set(session.scalars(select(CurriculumTopic.day_number)).all())

    inserted = 0
    for item in raw_items:
        day_number = int(item["day_number"])
        if day_number in existing_days:
            continue
        topic = CurriculumTopic(
            day_number=day_number,
            phase=item["phase"],
            title=item["title"],
            angle_hint=item["angle_hint"],
            target_format=item.get("target_format", "SINGLE"),
            authoritative_urls=item.get("authoritative_urls", []),
            status=TopicStatus.PENDING.value,
        )
        session.add(topic)
        inserted += 1

    if inserted > 0:
        session.commit()
    return inserted

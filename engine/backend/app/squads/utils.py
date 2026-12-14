from __future__ import annotations

import logging
import secrets

from fastapi import HTTPException, status
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import OperationFailure

logger = logging.getLogger(__name__)

Possible_Chars= "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def generate_code(length: int = 6) -> str:
    return "".join(secrets.choice(Possible_Chars) for _ in range(length))


async def generate_unique_code(
    db: AsyncIOMotorDatabase,
    length: int = 6,
    max_attempts: int = 5,
) -> str:
    for _ in range(max_attempts):
        code = generate_code(length)
        existing = await db.squads.find_one({"code": code})
        if not existing:
            return code
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Could not generate a unique squad code",
    )

async def ensure_squad_indexes(db: AsyncIOMotorDatabase) -> None:
    """Uniqueness the request handlers rely on, enforced by MongoDB.

    - A user can be a member of at most one squad. A unique multikey index applies
      across documents, so two concurrent joins/creates for the same user cannot
      both succeed. (Within one document, the join filter's ``$ne`` prevents dupes.)
    - Squad join codes are unique.

    Failure to build (e.g. existing duplicates in old data) is logged, not fatal:
    the handlers' own checks still apply, only the race protection is missing.
    """
    try:
        await db.squads.create_index(
            "members.user_id",
            name="one_squad_per_user",
            unique=True,
            partialFilterExpression={"members.user_id": {"$exists": True}},
        )
    except OperationFailure:
        logger.exception("could not build unique index on squads.members.user_id")
    try:
        await db.squads.create_index("code", name="unique_squad_code", unique=True)
    except OperationFailure:
        logger.exception("could not build unique index on squads.code")

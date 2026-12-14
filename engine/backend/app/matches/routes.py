from __future__ import annotations

from datetime import datetime, timezone

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument

from app.auth.dependencies import get_current_user
from app.auth.models import UserResponse
from app.database import get_database
from app.matches.models import (
    Match,
    MatchDetail,
    MatchRequest,
    MatchStatus,
    PoolStatus,
    SquadStatus,
)
from app.worker import (
    DENSITY_THRESHOLD,
    PATIENCE_LIMIT,
    evaluate_region,
    queue_squad,
)

router = APIRouter()


@router.post("/find", status_code=status.HTTP_202_ACCEPTED)
async def find(
    payload: MatchRequest,
    background_tasks: BackgroundTasks,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
) -> dict[str, str]:
    try:
        oid = ObjectId(payload.squad_id)
    except Exception:
        raise HTTPException(404, "Squad not found")

    squad = await db.squads.find_one({"_id": oid, "members.user_id": current_user.id})
    if not squad:
        raise HTTPException(404, "Squad not found")

    if not any(m["user_id"] == current_user.id and m.get("is_leader") for m in squad["members"]):
        raise HTTPException(403, "Only the unit leader can enter the pool")

    # Same atomic transition as POST /squads/{id}/enter: never requeues a squad
    # that a wave has claimed or that is already in a match.
    doc, queued = await queue_squad(db, squad)
    if queued:
        background_tasks.add_task(evaluate_region, db, doc["region_id"])
    elif doc is None:
        raise HTTPException(404, "Squad not found")
    elif doc["status"] != SquadStatus.SEARCHING.value:
        raise HTTPException(409, "Squad is already being matched")
    return {"status": SquadStatus.SEARCHING.value, "squad_id": payload.squad_id}


@router.get("/pool-status", response_model=PoolStatus)
async def pool_status(
    region_id: str,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
) -> PoolStatus:
    query = {"status": SquadStatus.SEARCHING.value, "region_id": region_id}
    units_searching = await db.squads.count_documents(query)

    oldest = await db.squads.find_one(query, sort=[("queued_at", 1)])
    oldest_wait_seconds = 0.0
    if oldest and oldest.get("queued_at"):
        queued_at = oldest["queued_at"]
        if queued_at.tzinfo is None:
            queued_at = queued_at.replace(tzinfo=timezone.utc)
        oldest_wait_seconds = (datetime.now(timezone.utc) - queued_at).total_seconds()

    return PoolStatus(
        region_id=region_id,
        units_searching=units_searching,
        density_threshold=DENSITY_THRESHOLD,
        oldest_wait_seconds=oldest_wait_seconds,
        patience_limit_seconds=PATIENCE_LIMIT.total_seconds(),
    )


@router.get("/{match_id}", response_model=MatchDetail)
async def get_match(
    match_id: str,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
) -> MatchDetail:
    try:
        oid = ObjectId(match_id)
    except Exception:
        raise HTTPException(404, "Match not found")

    match = await db.matches.find_one({"_id": oid})
    if not match:
        raise HTTPException(404, "Match not found")

    squad = await db.squads.find_one(
        {"_id": {"$in": [ObjectId(s) for s in match["squad_ids"]]},
         "members.user_id": current_user.id}
    )
    if not squad:
        raise HTTPException(403, "Squad is not part of this match")

    return MatchDetail(
        match_id=str(match["_id"]),
        room=match["room"],
        squad_ids=match["squad_ids"],
        confirmed_squads=match.get("confirmed_squads", []),
        status=match["status"],
        created_at=match["created_at"],
    )


@router.post("/{match_id}/confirm", response_model=Match)
async def confirm_match(
    match_id: str,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
) -> Match:
    squad = await db.squads.find_one({"members.user_id": current_user.id})
    if not squad:
        raise HTTPException(404, "You are not in a squad")
    squad_id = str(squad["_id"])

    try:
        oid = ObjectId(match_id)
    except Exception:
        raise HTTPException(404, "Match not found")

    match = await db.matches.find_one({"_id": oid})
    if not match:
        raise HTTPException(404, "Match not found")
    if squad_id not in match.get("squad_ids", []):
        raise HTTPException(403, "Squad is not part of this match")

    # Each step is a conditional write on the match document, so concurrent
    # confirmations and the expiry sweep can't undo each other.
    added = await db.matches.update_one(
        {"_id": oid, "status": MatchStatus.PROPOSED.value, "squad_ids": squad_id},
        {"$addToSet": {"confirmed_squads": squad_id}},  # a repeat confirm is a no-op
    )
    if added.matched_count == 0:
        current = await db.matches.find_one({"_id": oid})
        if current and current["status"] == MatchStatus.LOCKED.value:
            return current  # already locked: confirming again is harmless
        raise HTTPException(status.HTTP_409_CONFLICT, "This proposal has expired")

    # Lock exactly once, and only a proposal that is still open.
    locked = await db.matches.find_one_and_update(
        {
            "_id": oid,
            "status": MatchStatus.PROPOSED.value,
            "$expr": {"$setIsSubset": ["$squad_ids", "$confirmed_squads"]},
        },
        {"$set": {"status": MatchStatus.LOCKED.value}},
        return_document=ReturnDocument.AFTER,
    )
    if locked is not None:
        await db.squads.update_many(
            {
                "_id": {"$in": [ObjectId(s) for s in locked["squad_ids"]]},
                "match_id": match_id,
                "status": SquadStatus.PROPOSED.value,
            },
            {"$set": {"status": SquadStatus.LOCKED.value}},
        )
        return locked
    return await db.matches.find_one({"_id": oid})

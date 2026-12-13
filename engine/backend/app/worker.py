from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from math import floor
from uuid import uuid4

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.database import get_database
from app.matches import solver_bridge
from app.matches.models import MatchStatus, SquadStatus
from app.rooms import nearby_rooms

logger = logging.getLogger(__name__)

PROPOSAL_TTL = timedelta(minutes=10)
DENSITY_THRESHOLD = 6
REGION_CELL_DEG = 0.1
PATIENCE_LIMIT = timedelta(minutes=10)
LOCK_TTL = timedelta(seconds=30)
FAILSAFE_INTERVAL_SECONDS = 60


# The solver is CPU-bound and synchronous. Run it on its own thread so the
# event loop keeps serving API requests during a solve (the C++ core releases
# the GIL). One thread on purpose: MatchPoint runs a single matchmaking worker,
# so solves queue up and run one at a time instead of competing for CPU.
_SOLVER_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="matchpoint-solver")


async def _solve(squads: list[dict], rooms: list[dict]):
    return await asyncio.get_running_loop().run_in_executor(
        _SOLVER_POOL, solver_bridge.find_match, squads, rooms
    )


def region_id(lat: float, lon: float) -> str:
    return f"{floor(lat / REGION_CELL_DEG)}:{floor(lon / REGION_CELL_DEG)}"


# A squad enters the pool only from outside it. "idle" is where squads land
# after a proposal they didn't confirm expires; they may queue again.
POOL_ENTRY_FROM = ("forming", SquadStatus.IDLE.value)


async def queue_squad(db: AsyncIOMotorDatabase, squad: dict) -> tuple[dict | None, bool]:
    """Atomically move ``squad`` into the pool (status -> searching).

    One conditional update, so a double tap queues it once and a squad that a
    wave has claimed, or that is in a match, is never pulled back into the pool.
    Returns the current document and whether this call queued it.
    """
    doc = await db.squads.find_one_and_update(
        {"_id": squad["_id"], "status": {"$in": list(POOL_ENTRY_FROM)}},
        {
            "$set": {
                "status": SquadStatus.SEARCHING.value,
                "region_id": region_id(squad["lat"], squad["lon"]),
                "queued_at": datetime.now(timezone.utc),
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if doc is not None:
        return doc, True
    return await db.squads.find_one({"_id": squad["_id"]}), False


async def _book_room(db: AsyncIOMotorDatabase, room_id: str, match_id: str) -> bool:
    """Claim a venue for one match.

    A venue has a single match time, so it holds one match. The write applies
    only while the venue is free, so two waves (or a stale read of the room
    list) can never put two matches in it.
    """
    res = await db.rooms.update_one(
        {"_id": ObjectId(room_id), "booked_by": {"$exists": False}},
        {"$set": {"booked_by": match_id}},
    )
    return res.modified_count == 1


async def _release_room(db: AsyncIOMotorDatabase, room_id: str, match_id: str) -> None:
    """Free a venue, but only if this match still holds it."""
    if not ObjectId.is_valid(room_id):
        return
    await db.rooms.update_one(
        {"_id": ObjectId(room_id), "booked_by": match_id},
        {"$unset": {"booked_by": ""}},
    )


async def _acquire_lock(db: AsyncIOMotorDatabase, region: str) -> str | None:
    token = uuid4().hex
    now = datetime.now(timezone.utc)
    try:
        await db.matchmaking_locks.update_one(
            {"_id": region, "expires_at": {"$lt": now}},
            {"$set": {"owner": token, "expires_at": now + LOCK_TTL}},
            upsert=True,
        )
    except DuplicateKeyError:
        return None
    return token


async def _release_lock(db: AsyncIOMotorDatabase, region: str, token: str) -> None:
    await db.matchmaking_locks.delete_one({"_id": region, "owner": token})


async def _release_to_searching(db: AsyncIOMotorDatabase, ids: list[ObjectId]) -> None:
    if not ids:
        return
    await db.squads.update_many(
        {"_id": {"$in": ids}, "status": SquadStatus.BATCHING.value},
        {"$set": {"status": SquadStatus.SEARCHING.value}},
    )


async def evaluate_region(db: AsyncIOMotorDatabase, region: str | None) -> None:
    if not region:
        return
    base = {"status": SquadStatus.SEARCHING.value, "region_id": region}
    count = await db.squads.count_documents(base)
    if count == 0:
        return
    if count >= DENSITY_THRESHOLD:
        await run_region_wave(db, region)
        return
    cutoff = datetime.now(timezone.utc) - PATIENCE_LIMIT
    if await db.squads.count_documents({**base, "queued_at": {"$lt": cutoff}}):
        await run_region_wave(db, region)


async def run_region_wave(db: AsyncIOMotorDatabase, region: str) -> None:
    token = await _acquire_lock(db, region)
    if token is None:
        return
    try:
        candidates = await db.squads.find(
            {"status": SquadStatus.SEARCHING.value, "region_id": region}, {"_id": 1}
        ).to_list(length=None)

        claimed_docs = []
        for c in candidates:
            doc = await db.squads.find_one_and_update(
                {"_id": c["_id"], "status": SquadStatus.SEARCHING.value},
                {"$set": {"status": SquadStatus.BATCHING.value}},
            )
            if doc is not None:
                claimed_docs.append(doc)

        claimed_ids = [d["_id"] for d in claimed_docs]
        if len(claimed_docs) < 2:
            await _release_to_searching(db, claimed_ids)
            return

        room_docs = await nearby_rooms(db, claimed_docs)
        if not room_docs:
            await _release_to_searching(db, claimed_ids)
            return

        try:
            results = await _solve(claimed_docs, room_docs)
        except Exception:
            logger.exception("region %s solve failed", region)
            await _release_to_searching(db, claimed_ids)
            return

        grouped: dict[str, list[str]] = {}
        rooms_by_id = {}
        for res in results:
            if res.room is None:
                continue
            grouped.setdefault(res.room.id, []).append(res.squad_id)
            rooms_by_id[res.room.id] = res.room

        matched_ids: set[str] = set()
        now = datetime.now(timezone.utc)
        for room_id, squad_ids in grouped.items():
            if len(squad_ids) < 2:
                continue
            match_id = ObjectId()
            if not await _book_room(db, room_id, str(match_id)):
                continue  # venue taken since it was read; these squads stay in the pool
            try:
                await db.matches.insert_one(
                    {
                        "_id": match_id,
                        "room": rooms_by_id[room_id].model_dump(),
                        "squad_ids": squad_ids,
                        "confirmed_squads": [],
                        "status": MatchStatus.PROPOSED.value,
                        "created_at": now,
                    }
                )
            except Exception:
                await _release_room(db, room_id, str(match_id))
                raise
            await db.squads.update_many(
                # Only squads this wave still holds; never overwrite another state.
                {"_id": {"$in": [ObjectId(s) for s in squad_ids]}, "status": SquadStatus.BATCHING.value},
                {
                    "$set": {
                        "status": SquadStatus.PROPOSED.value,
                        "match_id": str(match_id),
                    }
                },
            )
            matched_ids.update(squad_ids)

        await _release_to_searching(
            db, [oid for oid in claimed_ids if str(oid) not in matched_ids]
        )
    finally:
        await _release_lock(db, region, token)


async def cleanup_stale_matches(db: AsyncIOMotorDatabase) -> None:
    cutoff = datetime.now(timezone.utc) - PROPOSAL_TTL
    stale = await db.matches.find(
        {"status": MatchStatus.PROPOSED.value, "created_at": {"$lt": cutoff}}
    ).to_list(length=None)

    for match in stale:
        # Cancel only a proposal that is still open: a match locked by a
        # confirmation that landed after the read above must stay locked.
        cancelled = await db.matches.find_one_and_update(
            {"_id": match["_id"], "status": MatchStatus.PROPOSED.value},
            {"$set": {"status": MatchStatus.CANCELLED.value}},
            return_document=ReturnDocument.AFTER,
        )
        if cancelled is None:
            continue
        room = cancelled.get("room") or {}
        if room.get("id"):
            await _release_room(db, room["id"], str(match["_id"]))  # venue free again
        # Confirmations are closed now, so this list is final.
        confirmed = cancelled.get("confirmed_squads", [])
        ghosts = [sid for sid in cancelled.get("squad_ids", []) if sid not in confirmed]
        mid = str(match["_id"])
        in_this_match = {"match_id": mid, "status": SquadStatus.PROPOSED.value}

        if ghosts:
            await db.squads.update_many(
                {"_id": {"$in": [ObjectId(s) for s in ghosts]}, **in_this_match},
                {"$set": {"status": SquadStatus.IDLE.value}},
            )
        if confirmed:
            await db.squads.update_many(
                {"_id": {"$in": [ObjectId(s) for s in confirmed]}, **in_this_match},
                {
                    "$set": {
                        "status": SquadStatus.SEARCHING.value,
                        "queued_at": datetime.now(timezone.utc),
                    }
                },
            )


async def run_worker_loop(interval_seconds: int = FAILSAFE_INTERVAL_SECONDS) -> None:
    while True:
        try:
            db = get_database()
            regions = await db.squads.distinct(
                "region_id", {"status": SquadStatus.SEARCHING.value}
            )
            for region in regions:
                await evaluate_region(db, region)
            await cleanup_stale_matches(db)
        except Exception:
            logger.exception("matchmaking worker iteration failed")
        await asyncio.sleep(interval_seconds)

"""A venue holds one match: a wave books it, later waves can't reuse it, and an
expired proposal gives it back."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from bson import ObjectId

from tests.test_venues import BANER_PUNE, _room, _two_squads_in_pool


async def _searching_squads(db, n: int, spot, start: float, tag: str = "") -> list[ObjectId]:
    """Squads already in the pool with no venue of their own."""
    from app.worker import region_id

    ids = []
    for i in range(n):
        res = await db.squads.insert_one({
            "code": f"RAW{tag}{i}",
            "sport": 0, "tier": 1, "lat": spot[0], "lon": spot[1],
            "max_distance": 10000, "start_time": start, "end_time": start + 7200,
            "capacity": 10, "format": "5V5", "paid": False, "price": 0,
            "members": [{"user_id": f"u{tag}{i}", "display_name": "x", "is_leader": True,
                         "joined_at": datetime.now(timezone.utc)}],
            "status": "searching", "region_id": region_id(*spot),
            "queued_at": datetime.now(timezone.utc),
        })
        ids.append(res.inserted_id)
    return ids


async def test_a_wave_books_the_venue_it_proposes(client, db):
    from app.worker import run_region_wave

    _, region = await _two_squads_in_pool(client, db, BANER_PUNE, BANER_PUNE)
    await run_region_wave(db, region)

    match = await db.matches.find_one({})
    room = await db.rooms.find_one({"_id": ObjectId(match["room"]["id"])})
    assert room["booked_by"] == str(match["_id"])


async def test_a_booked_venue_is_not_offered_to_the_next_wave(client, db):
    from app.worker import run_region_wave

    start = time.time() + 3600
    await db.rooms.insert_one(_room(BANER_PUNE, match_time=start))  # the only venue
    first = await _searching_squads(db, 2, BANER_PUNE, start)
    await run_region_wave(db, (await db.squads.find_one({"_id": first[0]}))["region_id"])
    assert await db.matches.count_documents({}) == 1

    second = await _searching_squads(db, 2, BANER_PUNE, start, tag="b")
    await run_region_wave(db, (await db.squads.find_one({"_id": second[0]}))["region_id"])

    assert await db.matches.count_documents({}) == 1  # no second match in the same venue
    for sid in second:
        assert (await db.squads.find_one({"_id": sid}))["status"] == "searching"


async def test_an_expired_proposal_frees_its_venue(client, db):
    from app.rooms import nearby_rooms
    from app.worker import cleanup_stale_matches, run_region_wave

    start = time.time() + 3600
    await db.rooms.insert_one(_room(BANER_PUNE, match_time=start))
    squads = await _searching_squads(db, 2, BANER_PUNE, start)
    await run_region_wave(db, (await db.squads.find_one({"_id": squads[0]}))["region_id"])
    await db.matches.update_many({}, {"$set": {"created_at": datetime.now(timezone.utc) - timedelta(minutes=11)}})

    await cleanup_stale_matches(db)

    room = await db.rooms.find_one({})
    assert "booked_by" not in room
    docs = [await db.squads.find_one({"_id": s}) for s in squads]
    assert len(await nearby_rooms(db, docs)) == 1


async def test_booking_a_venue_twice_fails_the_second_time(db):
    from app.worker import _book_room

    res = await db.rooms.insert_one(_room(BANER_PUNE))
    room_id = str(res.inserted_id)

    assert await _book_room(db, room_id, "match-1") is True
    assert await _book_room(db, room_id, "match-2") is False
    assert (await db.rooms.find_one({"_id": res.inserted_id}))["booked_by"] == "match-1"

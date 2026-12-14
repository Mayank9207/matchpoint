"""Venues pinned by squad creators: stored at the pin, found by distance,
removed with their squad, and usable for matching outside Bangalore."""
from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest
from bson import ObjectId

BANER_PUNE = (18.5590, 73.7868)
AUNDH_PUNE = (18.5679, 73.7997)  # about 1.7 km from Baner, same region cell
CENTRAL_BLR = (12.9716, 77.5946)


async def _auth(db, email: str) -> dict:
    from app.auth.jwt_utils import create_access_token

    res = await db.users.insert_one({
        "email": email,
        "display_name": email.split("@")[0],
        "is_verified": True,
        "auth_provider": "password",
        "created_at": datetime.now(timezone.utc),
    })
    return {"Authorization": f"Bearer {create_access_token(str(res.inserted_id))}"}


def _squad(spot, venue="Baner Turf", start=None, **overrides) -> dict:
    start = start or time.time() + 3600
    body = {
        "sport": 0, "tier": 1, "lat": spot[0], "lon": spot[1], "venue_name": venue,
        "max_distance": 10000, "start_time": start, "end_time": start + 7200,
        "capacity": 10, "format": "5V5", "paid": False, "price": 0,
    }
    body.update(overrides)
    return body


def _room(spot, sport=0, match_time=None, **extra) -> dict:
    return {
        "name": "room", "sport": sport, "desired_tier": 1, "capacity": 10,
        "match_time": match_time if match_time is not None else time.time() + 3600,
        "lat": spot[0], "lon": spot[1],
        "location": {"type": "Point", "coordinates": [spot[1], spot[0]]},
        **extra,
    }


async def test_create_squad_creates_venue_at_pin(client, db):
    headers = await _auth(db, "host@example.com")
    body = _squad(BANER_PUNE, venue="  Baner Turf  ")

    res = await client.post("/squads/create", json=body, headers=headers)

    assert res.status_code == 201, res.text
    squad = res.json()
    room = await db.rooms.find_one({"_id": ObjectId(squad["room_id"])})
    assert room["name"] == "Baner Turf"  # trimmed
    assert room["source"] == "user" and room["squad_id"] == squad["id"]
    assert (room["lat"], room["lon"]) == BANER_PUNE
    assert room["location"] == {"type": "Point", "coordinates": [BANER_PUNE[1], BANER_PUNE[0]]}
    assert room["sport"] == 0 and room["capacity"] == 10
    assert room["match_time"] == body["start_time"]


@pytest.mark.parametrize("overrides", [
    {"lat": 999}, {"lat": -91}, {"lon": 181}, {"venue_name": " x "}, {"venue_name": ""},
])
async def test_bad_location_or_venue_name_is_rejected(client, db, overrides):
    headers = await _auth(db, "host@example.com")

    res = await client.post("/squads/create", json=_squad(BANER_PUNE, **overrides), headers=headers)

    assert res.status_code == 422
    assert await db.rooms.count_documents({}) == 0


async def test_missing_venue_name_is_rejected(client, db):
    headers = await _auth(db, "host@example.com")
    body = _squad(BANER_PUNE)
    del body["venue_name"]

    res = await client.post("/squads/create", json=body, headers=headers)

    assert res.status_code == 422


async def test_nearby_rooms_only_returns_reachable_open_rooms(db):
    from app.rooms import nearby_rooms

    now = time.time()
    await db.rooms.insert_many([
        _room(AUNDH_PUNE, name="pune-football"),
        _room(CENTRAL_BLR, name="bangalore-football"),
        _room(AUNDH_PUNE, sport=2, name="pune-tennis"),
        _room(AUNDH_PUNE, match_time=now - 60, name="pune-already-started"),
    ])
    squads = [{"lat": BANER_PUNE[0], "lon": BANER_PUNE[1], "max_distance": 10000, "sport": 0}]

    found = await nearby_rooms(db, squads, now=now)

    assert [r["name"] for r in found] == ["pune-football"]


async def test_room_indexes_backfill_location_for_old_rooms(db):
    from app.rooms import ensure_room_indexes

    await db.rooms.insert_one({"name": "old", "lat": 12.97, "lon": 77.59, "sport": 0})

    await ensure_room_indexes(db)

    room = await db.rooms.find_one({"name": "old"})
    assert room["location"] == {"type": "Point", "coordinates": [77.59, 12.97]}
    indexes = await db.rooms.index_information()
    assert any(spec["key"] == [("location", "2dsphere")] for spec in indexes.values())


async def test_last_member_leaving_deletes_the_venue(client, db):
    headers = await _auth(db, "host@example.com")
    squad = (await client.post("/squads/create", json=_squad(BANER_PUNE), headers=headers)).json()

    res = await client.post(f"/squads/{squad['id']}/leave", headers=headers)

    assert res.status_code == 204
    assert await db.rooms.count_documents({}) == 0


async def _two_squads_in_pool(client, db, spot_a, spot_b):
    start = time.time() + 3600
    ids = []
    for email, spot in (("a@example.com", spot_a), ("b@example.com", spot_b)):
        headers = await _auth(db, email)
        squad = (await client.post(
            "/squads/create", json=_squad(spot, venue=email, start=start), headers=headers,
        )).json()
        entered = await client.post(f"/squads/{squad['id']}/enter", headers=headers)
        assert entered.status_code == 200, entered.text
        ids.append(squad["id"])
    region = (await db.squads.find_one({"_id": ObjectId(ids[0])}))["region_id"]
    return ids, region


async def test_two_squads_at_the_same_spot_in_pune_get_matched(client, db):
    from app.worker import run_region_wave

    ids, region = await _two_squads_in_pool(client, db, BANER_PUNE, BANER_PUNE)
    await run_region_wave(db, region)

    match = await db.matches.find_one({})
    assert match is not None, "no match proposed for two compatible squads at one spot"
    assert sorted(match["squad_ids"]) == sorted(ids)


async def test_two_squads_two_km_apart_in_pune_get_matched(client, db):
    from app.worker import run_region_wave

    ids, region = await _two_squads_in_pool(client, db, BANER_PUNE, AUNDH_PUNE)
    await run_region_wave(db, region)

    match = await db.matches.find_one({})
    assert match is not None, "no match proposed for two compatible squads 1.7 km apart"
    assert sorted(match["squad_ids"]) == sorted(ids)


# ── group_singletons: pure unit tests on engine objects ──────────────────────

def _eng(spot_squads, spot_rooms, size=1, capacity=10, max_distance=10000):
    from app.matches.solver_bridge import EngineRoom, EngineSquad, Sport, Tier

    t = 10_000.0
    squads = [
        EngineSquad(id=f"s{i}", size=size, sport=Sport(0), tier=Tier(1), lat=lat, lon=lon,
                    max_distance=max_distance, start_time=t - 100, end_time=t + 100)
        for i, (lat, lon) in enumerate(spot_squads)
    ]
    rooms = [
        EngineRoom(id=f"r{j}", sport=Sport(0), desired_tier=Tier(1), lat=lat, lon=lon,
                   capacity=capacity, match_time=t)
        for j, (lat, lon) in enumerate(spot_rooms)
    ]
    return squads, rooms


def test_lone_squads_in_range_are_gathered_into_one_venue():
    from app.matches.solver_bridge import group_singletons

    spots = [BANER_PUNE, AUNDH_PUNE, (18.5500, 73.8000)]
    squads, rooms = _eng(spots, spots)

    out = group_singletons({0: 0, 1: 1, 2: 2}, squads, rooms, 0.7, 0.3)

    assert len(set(out.values())) == 1 and len(out) == 3


def test_out_of_reach_venue_is_not_used():
    from app.matches.solver_bridge import group_singletons

    squads, rooms = _eng([BANER_PUNE, CENTRAL_BLR], [BANER_PUNE, CENTRAL_BLR])

    out = group_singletons({0: 0, 1: 1}, squads, rooms, 0.7, 0.3)

    assert out == {0: 0, 1: 1}


def test_full_venue_is_not_used():
    from app.matches.solver_bridge import group_singletons

    squads, rooms = _eng([BANER_PUNE, AUNDH_PUNE], [BANER_PUNE, AUNDH_PUNE], size=6, capacity=10)

    out = group_singletons({0: 0, 1: 1}, squads, rooms, 0.7, 0.3)

    assert out == {0: 0, 1: 1}


def test_shared_venue_stays_put_and_lone_squad_joins_it():
    from app.matches.solver_bridge import group_singletons

    squads, rooms = _eng([BANER_PUNE, BANER_PUNE, AUNDH_PUNE], [BANER_PUNE, AUNDH_PUNE])

    out = group_singletons({0: 0, 1: 0, 2: 1}, squads, rooms, 0.7, 0.3)

    assert out == {0: 0, 1: 0, 2: 0}


def test_unplaced_squad_joins_an_occupied_venue():
    from app.matches.solver_bridge import group_singletons

    squads, rooms = _eng([BANER_PUNE, AUNDH_PUNE], [BANER_PUNE])

    out = group_singletons({0: 0}, squads, rooms, 0.7, 0.3)

    assert out == {0: 0, 1: 0}

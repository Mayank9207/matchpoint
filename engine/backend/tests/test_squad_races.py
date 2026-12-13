"""Concurrent squad requests: joins, entering the pool, leaving.

Requests run through asyncio.gather against a real MongoDB, so they interleave at
every await the way two simultaneous HTTP requests do in one uvicorn process.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

import pytest_asyncio
from bson import ObjectId

SPOT = (18.5590, 73.7868)


@pytest_asyncio.fixture
async def indexed(db):
    """The app creates these at startup; the in-process test client skips lifespan."""
    from app.rooms import ensure_room_indexes
    from app.squads.utils import ensure_squad_indexes

    await ensure_room_indexes(db)
    await ensure_squad_indexes(db)
    return db


async def _user(db, email: str) -> tuple[str, dict]:
    from app.auth.jwt_utils import create_access_token

    res = await db.users.insert_one({
        "email": email,
        "display_name": email.split("@")[0],
        "is_verified": True,
        "auth_provider": "password",
        "created_at": datetime.now(timezone.utc),
    })
    uid = str(res.inserted_id)
    return uid, {"Authorization": f"Bearer {create_access_token(uid)}"}


def _body(capacity: int = 10) -> dict:
    start = time.time() + 3600
    return {
        "sport": 0, "tier": 1, "lat": SPOT[0], "lon": SPOT[1], "venue_name": "Baner Turf",
        "max_distance": 10000, "start_time": start, "end_time": start + 7200,
        "capacity": capacity, "format": "5V5", "paid": False, "price": 0,
    }


async def _create(client, headers, capacity: int = 10) -> dict:
    res = await client.post("/squads/create", json=_body(capacity), headers=headers)
    assert res.status_code == 201, res.text
    return res.json()


def _codes(*responses) -> list[int]:
    return sorted(r.status_code for r in responses)


# ---------- joining ----------

async def test_two_users_racing_for_the_last_seat_only_one_gets_it(client, indexed):
    _, leader = await _user(indexed, "lead@x.com")
    squad = await _create(client, leader, capacity=2)
    _, a = await _user(indexed, "a@x.com")
    _, b = await _user(indexed, "b@x.com")

    ra, rb = await asyncio.gather(
        client.post("/squads/join", json={"code": squad["code"]}, headers=a),
        client.post("/squads/join", json={"code": squad["code"]}, headers=b),
    )

    assert _codes(ra, rb) == [200, 409]
    doc = await indexed.squads.find_one({"_id": ObjectId(squad["id"])})
    assert len(doc["members"]) == 2


async def test_joining_a_full_squad_returns_409(client, indexed):
    _, leader = await _user(indexed, "lead@x.com")
    squad = await _create(client, leader, capacity=2)
    _, a = await _user(indexed, "a@x.com")
    _, b = await _user(indexed, "b@x.com")
    assert (await client.post("/squads/join", json={"code": squad["code"]}, headers=a)).status_code == 200

    res = await client.post("/squads/join", json={"code": squad["code"]}, headers=b)

    assert res.status_code == 409
    assert "full" in res.json()["detail"].lower()


async def test_double_tapping_join_adds_the_member_once(client, indexed):
    _, leader = await _user(indexed, "lead@x.com")
    squad = await _create(client, leader)
    uid, a = await _user(indexed, "a@x.com")

    r1, r2 = await asyncio.gather(
        client.post("/squads/join", json={"code": squad["code"]}, headers=a),
        client.post("/squads/join", json={"code": squad["code"]}, headers=a),
    )

    assert _codes(r1, r2) == [200, 409]
    doc = await indexed.squads.find_one({"_id": ObjectId(squad["id"])})
    assert [m["user_id"] for m in doc["members"]].count(uid) == 1


async def test_one_user_racing_to_join_two_squads_ends_up_in_one(client, indexed):
    _, l1 = await _user(indexed, "l1@x.com")
    _, l2 = await _user(indexed, "l2@x.com")
    s1 = await _create(client, l1)
    s2 = await _create(client, l2)
    uid, a = await _user(indexed, "a@x.com")

    r1, r2 = await asyncio.gather(
        client.post("/squads/join", json={"code": s1["code"]}, headers=a),
        client.post("/squads/join", json={"code": s2["code"]}, headers=a),
    )

    assert _codes(r1, r2) == [200, 409]
    assert await indexed.squads.count_documents({"members.user_id": uid}) == 1


async def test_racing_create_and_join_leaves_user_in_one_squad_and_no_orphan_venue(client, indexed):
    _, l1 = await _user(indexed, "l1@x.com")
    s1 = await _create(client, l1)
    uid, a = await _user(indexed, "a@x.com")

    rc, rj = await asyncio.gather(
        client.post("/squads/create", json=_body(), headers=a),
        client.post("/squads/join", json={"code": s1["code"]}, headers=a),
    )

    assert sorted([rc.status_code, rj.status_code]) in ([200, 409], [201, 409])
    assert await indexed.squads.count_documents({"members.user_id": uid}) == 1
    # Every venue still belongs to a live squad.
    async for room in indexed.rooms.find({"source": "user"}):
        assert await indexed.squads.count_documents({"_id": ObjectId(room["squad_id"])}) == 1


async def test_cannot_join_a_squad_that_is_being_matched(client, indexed):
    _, leader = await _user(indexed, "lead@x.com")
    squad = await _create(client, leader)
    await indexed.squads.update_one({"_id": ObjectId(squad["id"])}, {"$set": {"status": "batching"}})
    _, a = await _user(indexed, "a@x.com")

    res = await client.post("/squads/join", json={"code": squad["code"]}, headers=a)

    assert res.status_code == 409
    doc = await indexed.squads.find_one({"_id": ObjectId(squad["id"])})
    assert len(doc["members"]) == 1


# ---------- entering the pool ----------

async def test_double_tapping_enter_queues_the_squad_once(client, indexed):
    _, leader = await _user(indexed, "lead@x.com")
    squad = await _create(client, leader)

    r1, r2 = await asyncio.gather(
        client.post(f"/squads/{squad['id']}/enter", headers=leader),
        client.post(f"/squads/{squad['id']}/enter", headers=leader),
    )

    assert _codes(r1, r2) == [200, 200]  # the second tap is a no-op, not an error
    assert {r1.json()["status"], r2.json()["status"]} == {"searching"}


async def test_a_squad_back_from_an_expired_proposal_can_enter_again(client, indexed):
    _, leader = await _user(indexed, "lead@x.com")
    squad = await _create(client, leader)
    await indexed.squads.update_one({"_id": ObjectId(squad["id"])}, {"$set": {"status": "idle"}})

    res = await client.post(f"/squads/{squad['id']}/enter", headers=leader)

    assert res.status_code == 200 and res.json()["status"] == "searching"


async def test_entering_does_not_pull_a_squad_out_of_a_wave_or_a_match(client, indexed):
    _, leader = await _user(indexed, "lead@x.com")
    squad = await _create(client, leader)
    for state in ("batching", "proposed", "locked"):
        await indexed.squads.update_one({"_id": ObjectId(squad["id"])}, {"$set": {"status": state}})

        enter = await client.post(f"/squads/{squad['id']}/enter", headers=leader)
        find = await client.post("/matches/find", json={"squad_id": squad["id"]}, headers=leader)

        assert (enter.status_code, find.status_code) == (409, 409), state
        doc = await indexed.squads.find_one({"_id": ObjectId(squad["id"])})
        assert doc["status"] == state


async def test_only_the_leader_can_queue_the_squad_via_find(client, indexed):
    _, leader = await _user(indexed, "lead@x.com")
    squad = await _create(client, leader)
    _, member = await _user(indexed, "m@x.com")
    assert (await client.post("/squads/join", json={"code": squad["code"]}, headers=member)).status_code == 200

    res = await client.post("/matches/find", json={"squad_id": squad["id"]}, headers=member)

    assert res.status_code == 403
    doc = await indexed.squads.find_one({"_id": ObjectId(squad["id"])})
    assert doc["status"] == "forming"


# ---------- leaving ----------

async def _squad_with(client, db, n_members: int, tag: str = "") -> tuple[dict, list[dict]]:
    """A squad of n members; returns it and their auth headers, leader first."""
    _, leader = await _user(db, f"lead{tag}@x.com")
    squad = await _create(client, leader)
    headers = [leader]
    for i in range(n_members - 1):
        _, h = await _user(db, f"m{i}{tag}@x.com")
        assert (await client.post("/squads/join", json={"code": squad["code"]}, headers=h)).status_code == 200
        headers.append(h)
    return squad, headers


async def test_last_two_members_leaving_together_delete_the_squad_and_venue(client, indexed):
    # Timing-dependent race: repeat so the old read-then-write code fails reliably.
    for round_ in range(10):
        squad, (leader, member) = await _squad_with(client, indexed, 2, tag=str(round_))

        r1, r2 = await asyncio.gather(
            client.post(f"/squads/{squad['id']}/leave", headers=leader),
            client.post(f"/squads/{squad['id']}/leave", headers=member),
        )

        assert _codes(r1, r2) == [204, 204]
        assert await indexed.squads.count_documents({"_id": ObjectId(squad["id"])}) == 0, round_
        assert await indexed.rooms.count_documents({"squad_id": squad["id"]}) == 0, round_


async def test_leader_and_member_leaving_together_leave_a_leader_behind(client, indexed):
    squad, (leader, first, second) = await _squad_with(client, indexed, 3)

    r1, r2 = await asyncio.gather(
        client.post(f"/squads/{squad['id']}/leave", headers=leader),
        client.post(f"/squads/{squad['id']}/leave", headers=first),
    )

    assert _codes(r1, r2) == [204, 204]
    doc = await indexed.squads.find_one({"_id": ObjectId(squad["id"])})
    assert len(doc["members"]) == 1
    assert doc["members"][0]["is_leader"] is True


async def test_cannot_leave_while_a_wave_is_matching_the_squad(client, indexed):
    squad, (leader, member) = await _squad_with(client, indexed, 2)
    await indexed.squads.update_one({"_id": ObjectId(squad["id"])}, {"$set": {"status": "batching"}})

    res = await client.post(f"/squads/{squad['id']}/leave", headers=member)

    assert res.status_code == 409
    doc = await indexed.squads.find_one({"_id": ObjectId(squad["id"])})
    assert len(doc["members"]) == 2


async def test_leaving_a_squad_you_are_not_in_returns_400(client, indexed):
    squad, _ = await _squad_with(client, indexed, 1)
    _, stranger = await _user(indexed, "s@x.com")

    res = await client.post(f"/squads/{squad['id']}/leave", headers=stranger)

    assert res.status_code == 400

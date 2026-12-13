"""Ready check under concurrency: confirmations racing each other and racing the
expiry sweep. Real MongoDB; requests interleave through asyncio.gather."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from bson import ObjectId

from tests.test_squad_races import _codes, _create, _user, indexed  # noqa: F401  (fixture)


async def _proposal(client, db, tag: str = "", age_minutes: int = 0) -> tuple[ObjectId, list[str], list[dict]]:
    """Two squads in a proposed match. Returns match id, squad ids, leader headers."""
    squad_ids, headers = [], []
    for side in ("a", "b"):
        _, h = await _user(db, f"{side}{tag}@x.com")
        squad = await _create(client, h)
        squad_ids.append(squad["id"])
        headers.append(h)
    res = await db.matches.insert_one({
        "room": {"id": str(ObjectId()), "sport": 0, "desired_tier": 1, "lat": 0, "lon": 0, "capacity": 10, "match_time": 0},
        "squad_ids": squad_ids,
        "confirmed_squads": [],
        "status": "proposed",
        "created_at": datetime.now(timezone.utc) - timedelta(minutes=age_minutes),
    })
    await db.squads.update_many(
        {"_id": {"$in": [ObjectId(s) for s in squad_ids]}},
        {"$set": {"status": "proposed", "match_id": str(res.inserted_id)}},
    )
    return res.inserted_id, squad_ids, headers


async def _statuses(db, squad_ids) -> list[str]:
    return [(await db.squads.find_one({"_id": ObjectId(s)}))["status"] for s in squad_ids]


async def test_last_two_confirmations_together_lock_the_match(client, indexed):
    mid, squad_ids, (a, b) = await _proposal(client, indexed)

    ra, rb = await asyncio.gather(
        client.post(f"/matches/{mid}/confirm", headers=a),
        client.post(f"/matches/{mid}/confirm", headers=b),
    )

    assert _codes(ra, rb) == [200, 200]
    match = await indexed.matches.find_one({"_id": mid})
    assert match["status"] == "locked"
    assert sorted(match["confirmed_squads"]) == sorted(squad_ids)
    assert await _statuses(indexed, squad_ids) == ["locked", "locked"]


async def test_confirming_an_expired_proposal_does_not_revive_it(client, indexed):
    mid, squad_ids, (a, b) = await _proposal(client, indexed, age_minutes=11)
    assert (await client.post(f"/matches/{mid}/confirm", headers=a)).status_code == 200
    from app.worker import cleanup_stale_matches
    await cleanup_stale_matches(indexed)

    res = await client.post(f"/matches/{mid}/confirm", headers=b)

    assert res.status_code == 409
    assert (await indexed.matches.find_one({"_id": mid}))["status"] == "cancelled"
    assert "locked" not in await _statuses(indexed, squad_ids)


async def test_expiry_sweep_never_cancels_a_locked_match(client, indexed):
    mid, squad_ids, (a, b) = await _proposal(client, indexed, age_minutes=11)
    for h in (a, b):
        assert (await client.post(f"/matches/{mid}/confirm", headers=h)).status_code == 200
    from app.worker import cleanup_stale_matches

    await cleanup_stale_matches(indexed)

    assert (await indexed.matches.find_one({"_id": mid}))["status"] == "locked"
    assert await _statuses(indexed, squad_ids) == ["locked", "locked"]


async def test_final_confirmation_racing_the_expiry_sweep_ends_consistent(client, indexed):
    from app.worker import cleanup_stale_matches

    for round_ in range(10):
        mid, squad_ids, (a, b) = await _proposal(client, indexed, tag=str(round_), age_minutes=11)
        assert (await client.post(f"/matches/{mid}/confirm", headers=a)).status_code == 200

        _, confirm = await asyncio.gather(
            cleanup_stale_matches(indexed),
            client.post(f"/matches/{mid}/confirm", headers=b),
        )

        match = await indexed.matches.find_one({"_id": mid})
        statuses = await _statuses(indexed, squad_ids)
        told_locked = confirm.status_code == 200 and confirm.json()["status"] == "locked"
        if told_locked:  # a lock the user was told about must stick
            assert match["status"] == "locked", round_
        if match["status"] == "locked":
            assert statuses == ["locked", "locked"], round_
        else:
            assert match["status"] == "cancelled", round_
            assert "locked" not in statuses and "proposed" not in statuses, round_

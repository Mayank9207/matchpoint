from __future__ import annotations
from bson import ObjectId
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError

from app.auth.dependencies import get_current_user
from app.auth.models import UserResponse
from app.database import get_database
from app.rooms import build_user_room
from app.matches.models import SquadStatus
from app.squads.models import SquadCreate, SquadJoin, SquadMember, SquadResponse
from app.squads.utils import generate_unique_code
from app.worker import evaluate_region, region_id

router = APIRouter()

# Squads people may join: not yet claimed by a matchmaking wave or in a match.
JOINABLE = ("forming", SquadStatus.IDLE.value, SquadStatus.SEARCHING.value)
MAX_CAPACITY = 22  # SquadCreate's upper bound; used for squads stored without a capacity


def _already_in_squad() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="already in squad, leave first to join new one",
    )


def _dup_on(exc: DuplicateKeyError, field: str) -> bool:
    return field in ((exc.details or {}).get("keyPattern") or {})


@router.get("/pool/count")
async def pool_count(
    db: AsyncIOMotorDatabase = Depends(get_database),
) -> dict[str, int]:
    count = await db.squads.count_documents(
        {"status": {"$in": [SquadStatus.SEARCHING.value, SquadStatus.BATCHING.value]}}
    )
    return {"count": count}


@router.post("/create", response_model=SquadResponse, status_code=status.HTTP_201_CREATED)
async def create_squad(
    payload: SquadCreate,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
) -> SquadResponse:
    existing=await db.squads.find_one({"members.user_id":current_user.id})

    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="already in squad, leave first to join new one",
        )
    
    code = await generate_unique_code(db)

    now=datetime.now(timezone.utc)

    leader_member={
        "user_id":current_user.id,
        "display_name":current_user.display_name,
        "is_leader":True,
        "joined_at":now,
    }

    # The pinned spot becomes a venue other squads nearby can be matched into.
    squad_oid = ObjectId()
    room_result = await db.rooms.insert_one(
        build_user_room(payload=payload, squad_id=str(squad_oid), user_id=current_user.id, now=now)
    )

    squad_doc = {
        "_id": squad_oid,
        "code": code,
        "sport": payload.sport,
        "tier": payload.tier,
        "lat": payload.lat,
        "lon": payload.lon,
        "max_distance": payload.max_distance,
        "start_time": payload.start_time,
        "end_time": payload.end_time,
        "capacity": payload.capacity,
        "format": payload.format,
        "overs": payload.overs,
        "paid": payload.paid,
        "price": payload.price,
        "members": [leader_member],
        "status": "forming",
        "created_at": now,
        "room_id": str(room_result.inserted_id),
        "venue_name": payload.venue_name,
    }

    # The unique indexes are the real guards: a concurrent join or create for this
    # user, or a code collision, fails here even though the checks above passed.
    for attempt in range(3):
        try:
            await db.squads.insert_one(squad_doc)
            return squad_doc
        except DuplicateKeyError as exc:
            if _dup_on(exc, "code") and attempt < 2:
                squad_doc["code"] = await generate_unique_code(db)
                continue
            await db.rooms.delete_one({"_id": room_result.inserted_id})
            if _dup_on(exc, "members.user_id"):
                raise _already_in_squad()
            raise
        except Exception:
            await db.rooms.delete_one({"_id": room_result.inserted_id})
            raise


@router.post("/join", response_model=SquadResponse)
async def join_squad(
    payload: SquadJoin,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
) -> SquadResponse:
    if await db.squads.find_one({"members.user_id": current_user.id}):
        raise _already_in_squad()

    code = payload.code.upper()
    new_member = {
        "user_id": current_user.id,
        "display_name": current_user.display_name,
        "is_leader": False,
        "joined_at": datetime.now(timezone.utc),
    }

    # One atomic conditional update: the seat check and the push happen together,
    # so two people racing for the last seat cannot both get it.
    try:
        result = await db.squads.update_one(
            {
                "code": code,
                "status": {"$in": list(JOINABLE)},
                "members.user_id": {"$ne": current_user.id},
                "$expr": {
                    "$lt": [
                        {"$size": "$members"},
                        {"$ifNull": ["$capacity", MAX_CAPACITY]},
                    ]
                },
            },
            {"$push": {"members": new_member}},
        )
    except DuplicateKeyError:
        # Unique index: this user joined or created another squad concurrently.
        raise _already_in_squad()

    squad = await db.squads.find_one({"code": code})
    if result.modified_count == 1:
        return squad
    # Nothing changed: say why.
    if not squad:
        raise HTTPException(404, "Squad not found")
    if any(m["user_id"] == current_user.id for m in squad["members"]):
        raise HTTPException(status.HTTP_409_CONFLICT, "already a member of this squad")
    if squad.get("status") not in JOINABLE:
        raise HTTPException(status.HTTP_409_CONFLICT, "squad is already being matched")
    raise HTTPException(status.HTTP_409_CONFLICT, "squad is full")


@router.post("/{squad_id}/enter", response_model=SquadResponse)
async def enter_pool(
    squad_id: str,
    background_tasks: BackgroundTasks,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
) -> SquadResponse:
    try:
        oid = ObjectId(squad_id)
    except Exception:
        raise HTTPException(404, "Squad not found")

    squad = await db.squads.find_one({"_id": oid})
    if not squad:
        raise HTTPException(404, "Squad not found")

    leader = next(
        (m for m in squad["members"] if m["user_id"] == current_user.id and m.get("is_leader")),
        None,
    )
    if not leader:
        raise HTTPException(403, "Only the unit leader can enter the pool")

    if squad.get("status") != "forming":
        raise HTTPException(409, "Squad is already in the pool")

    rid = region_id(squad["lat"], squad["lon"])
    now = datetime.now(timezone.utc)
    await db.squads.update_one(
        {"_id": oid},
        {"$set": {"status": "searching", "region_id": rid, "queued_at": now}},
    )

    background_tasks.add_task(evaluate_region, db, rid)

    return await db.squads.find_one({"_id": oid})


@router.get("/current", response_model=SquadResponse)
async def current_squad(
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
) -> SquadResponse:
    squad = await db.squads.find_one({"members.user_id": current_user.id})
    if not squad:
        raise HTTPException(404, "No active squad")
    return squad


@router.get("/{squad_id}", response_model=SquadResponse)
async def get_squad(
    squad_id: str,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
) -> SquadResponse:
    try:
        oid=ObjectId(squad_id)
    except Exception :
        raise HTTPException(404,"Squad not found")
    

    squad=await db.squads.find_one({"_id":oid})
    if not squad:
        raise HTTPException(404,"Squad not found")
    
    
    member_ids = [m["user_id"] for m in squad["members"]]
    if current_user.id not in member_ids:
      raise HTTPException(404, "Squad not found")
    
    return squad

@router.post("/{squad_id}/leave", status_code=status.HTTP_204_NO_CONTENT)
async def leave_squad(
    squad_id: str,
    background_tasks: BackgroundTasks,
    current_user: UserResponse = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
) -> None:
    try:
        oid=ObjectId(squad_id)
    except Exception:
        raise HTTPException(404,"Squad not found")

    squad=await db.squads.find_one({"_id":oid})
    if not squad:
        raise  HTTPException(404,"Squad not found")

    member_ids = [m["user_id"] for m in squad["members"]]

    if current_user.id not in member_ids:
        raise HTTPException(status_code=400, detail="You are not a member of this squad")

    background_tasks.add_task(evaluate_region, db, squad.get("region_id"))

    if len(squad["members"])==1:
        await db.squads.delete_one({"_id":oid})
        # Its venue goes with it; any match already made keeps its own copy.
        await db.rooms.delete_one({"squad_id": squad_id, "source": "user"})
        return
    
    await db.squads.update_one(
        {"_id":oid},
        {"$pull":{"members":{"user_id":current_user.id}}}
    )

    leaving_member = next(m for m in squad["members"] if m["user_id"] == current_user.id)
    if leaving_member.get("is_leader"):
        remaining_members = [m for m in squad["members"] if m["user_id"] != current_user.id]
        next_leader = min(remaining_members, key=lambda x: x["joined_at"])

        await db.squads.update_one(
            {
                "_id":oid,
                "members.user_id":next_leader["user_id"]
            },
            {
                "$set":{"members.$.is_leader":True}
            })

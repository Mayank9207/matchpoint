"""Venues ("rooms"): built from the spot a squad pins, found by distance.

A squad's creator pins where they want to play; that spot becomes a venue
other nearby squads can be matched into. Matching only loads venues that
some squad in the wave could actually reach.
"""
from __future__ import annotations

import time
from datetime import datetime

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.matches.solver_bridge import haversine_m

# MongoDB's $centerSphere takes a radius in radians of this sphere.
EARTH_RADIUS_M = 6_378_100


def geo_point(lat: float, lon: float) -> dict:
    """GeoJSON point. GeoJSON order is [longitude, latitude]."""
    return {"type": "Point", "coordinates": [lon, lat]}


def build_user_room(
    *, payload, squad_id: str, user_id: str, now: datetime
) -> dict:
    """The venue a new squad pinned, carrying the squad's own match settings."""
    return {
        "name": payload.venue_name,
        "sport": payload.sport,
        "desired_tier": payload.tier,
        "capacity": payload.capacity,
        "match_time": payload.start_time,
        "paid": payload.paid,
        "price": payload.price,
        "lat": payload.lat,
        "lon": payload.lon,
        "location": geo_point(payload.lat, payload.lon),
        "source": "user",
        "created_by": user_id,
        "squad_id": squad_id,
        "created_at": now,
    }


async def ensure_room_indexes(db: AsyncIOMotorDatabase) -> None:
    """Give older rooms a GeoJSON location, then index it for distance queries."""
    await db.rooms.update_many(
        {
            "location": {"$exists": False},
            "lat": {"$type": "number"},
            "lon": {"$type": "number"},
        },
        [{"$set": {"location": {"type": "Point", "coordinates": ["$lon", "$lat"]}}}],
    )
    await db.rooms.create_index([("location", "2dsphere")])


async def nearby_rooms(
    db: AsyncIOMotorDatabase, squads: list[dict], now: float | None = None
) -> list[dict]:
    """Free rooms that at least one of ``squads`` could reach, for their sports, not yet past.

    Searches one circle around the squads' centre. Its radius is the largest
    (distance from centre to squad + that squad's max_distance), so by the
    triangle inequality every room within any squad's reach is inside it. The
    solver still applies the exact per-squad checks.
    """
    if not squads:
        return []
    lat_c = sum(s["lat"] for s in squads) / len(squads)
    lon_c = sum(s["lon"] for s in squads) / len(squads)
    reach_m = max(
        haversine_m(lat_c, lon_c, s["lat"], s["lon"]) + float(s["max_distance"])
        for s in squads
    )
    query = {
        "location": {
            "$geoWithin": {"$centerSphere": [[lon_c, lat_c], reach_m / EARTH_RADIUS_M]}
        },
        "sport": {"$in": sorted({int(s["sport"]) for s in squads})},
        "match_time": {"$gte": time.time() if now is None else now},
        "booked_by": {"$exists": False},  # a venue holds one match
    }
    return await db.rooms.find(query).to_list(length=None)

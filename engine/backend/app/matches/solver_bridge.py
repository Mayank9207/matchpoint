from __future__ import annotations

import sys
from pathlib import Path

from app.matches.models import MatchRequest, MatchResponse, RoomInfo

ENGINE_ROOT = Path(__file__).resolve().parents[3]
_CPP_BUILD = ENGINE_ROOT / "cpp" / "build"

for _p in (str(ENGINE_ROOT), str(_CPP_BUILD)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from models import Room as EngineRoom  # noqa: E402
from models import Sport, Tier  # noqa: E402
from models import Squad as EngineSquad  # noqa: E402
from scoring import is_feasible, score  # noqa: E402
from utils import haversine_m  # noqa: E402

import solver_cpp  # type: ignore  # noqa: E402


def _to_engine_squad(doc: dict) -> EngineSquad:
    return EngineSquad(
        id=str(doc["_id"]),
        size=len(doc["members"]),
        sport=Sport(int(doc["sport"])),
        tier=Tier(int(doc["tier"])),
        lat=doc["lat"],
        lon=doc["lon"],
        max_distance=float(doc["max_distance"]),
        start_time=float(doc["start_time"]),
        end_time=float(doc["end_time"]),
    )


def _to_engine_room(doc: dict) -> EngineRoom:
    return EngineRoom(
        id=str(doc["_id"]),
        sport=Sport(int(doc["sport"])),
        desired_tier=Tier(int(doc["desired_tier"])),
        lat=doc["lat"],
        lon=doc["lon"],
        capacity=int(doc["capacity"]),
        match_time=float(doc["match_time"]),
    )


def group_singletons(
    assignment: dict[int, int],
    squads: list[EngineSquad],
    rooms: list[EngineRoom],
    w_dist: float,
    w_tier: float,
) -> dict[int, int]:
    """Gather squads so venues end up with 0 or 2+ squads where possible.

    The solver maximises players placed, then minimises cost, but a match
    needs at least two squads in one venue. When squads pin their own venues,
    each sits alone at distance 0 and nobody matches. This pass moves a squad
    that is alone in a venue, or unplaced, into the cheapest feasible venue
    that already holds a squad and has space.

    Terminates: every move either empties a one-squad venue or places an
    unplaced squad, so (non-empty venues + unplaced squads) drops by one each
    time. A heuristic: it does not re-optimise total cost.
    """
    load = [0] * len(rooms)
    count = [0] * len(rooms)
    for s, r in assignment.items():
        load[r] += squads[s].size
        count[r] += 1

    moved = True
    while moved:
        moved = False
        for s in range(len(squads)):
            here = assignment.get(s)
            if here is not None and count[here] != 1:
                continue  # already shares a venue
            best = None
            for r, room in enumerate(rooms):
                if r == here or count[r] == 0:
                    continue
                if load[r] + squads[s].size > room.capacity or not is_feasible(squads[s], room):
                    continue
                c = score(squads[s], room, w_dist, w_tier)
                if best is None or c < best[0]:
                    best = (c, r)
            if best is None:
                continue
            target = best[1]
            if here is not None:
                load[here] -= squads[s].size
                count[here] -= 1
            assignment[s] = target
            load[target] += squads[s].size
            count[target] += 1
            moved = True
    return assignment


def find_match(
    squads: list[dict],
    rooms: list[dict],
    request: MatchRequest | None = None,
) -> list[MatchResponse]:
    if not squads or not rooms:
        return []

    w_dist = request.w_dist if request else 0.7
    w_tier = request.w_tier if request else 0.3
    max_iter = request.max_iter if request else 100

    eng_squads = [_to_engine_squad(s) for s in squads]
    eng_rooms = [_to_engine_room(r) for r in rooms]

    assignment, _total_cost = solver_cpp.solve_heuristic_cpp(
        eng_squads, eng_rooms, w_dist, w_tier, max_iter
    )
    assignment = group_singletons(dict(assignment), eng_squads, eng_rooms, w_dist, w_tier)

    results: list[MatchResponse] = []
    for squad_idx, room_idx in assignment.items():
        room_doc = rooms[room_idx]
        eng_s, eng_r = eng_squads[squad_idx], eng_rooms[room_idx]
        results.append(
            MatchResponse(
                match_id="",
                squad_id=str(squads[squad_idx]["_id"]),
                room=RoomInfo(
                    id=str(room_doc["_id"]),
                    name=room_doc.get("name"),
                    sport=int(room_doc["sport"]),
                    desired_tier=int(room_doc["desired_tier"]),
                    lat=room_doc["lat"],
                    lon=room_doc["lon"],
                    capacity=int(room_doc["capacity"]),
                    match_time=float(room_doc["match_time"]),
                    image_url=room_doc.get("image_url"),
                    paid=bool(room_doc.get("paid", False)),
                    price=int(room_doc.get("price", 0)),
                ),
                distance_m=haversine_m(eng_s.lat, eng_s.lon, eng_r.lat, eng_r.lon),
                cost=score(eng_s, eng_r, w_dist, w_tier),
            )
        )
    return results

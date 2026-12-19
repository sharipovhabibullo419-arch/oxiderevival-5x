"""Line-of-sight checks for containers using the same server-owned structures as the wall guard.

No client-supplied ray or coordinates are trusted. Doors use their current
server-side open state. Absent precise mesh triangles, use conservative crossing
logic; never fill an entire doorway/window opening with a fake wall.
"""
from __future__ import annotations
import math
from construction_guard import evidence, shape


def blocked_by_building(server, player_pos, target_pos, target_id=None, max_distance=10.0):
    world = getattr(server, 'world', None)
    if world is None:
        return False
    cells = getattr(world, 'wall_cells', None)
    if cells is None:
        return False
    # Camera/hand height -> actual loot center; network positions are server-owned.
    a = (float(player_pos[0]), float(player_pos[1]) + 1.3, float(player_pos[2]))
    b = (float(target_pos[0]), float(target_pos[1]) + 0.45, float(target_pos[2]))
    if not all(math.isfinite(v) for v in a + b):
        return True
    if math.dist(a, b) > max_distance:
        return True
    # Static 8m construction spatial index, limit scans to relevant corridor.
    pad = 3.5
    x0, x1 = math.floor((min(a[0], b[0])-pad)/8), math.floor((max(a[0], b[0])+pad)/8)
    z0, z1 = math.floor((min(a[2], b[2])-pad)/8), math.floor((max(a[2], b[2])+pad)/8)
    ids = set()
    for gx in range(x0, x1+1):
        for gz in range(z0, z1+1):
            ids.update(cells.get((gx, gz), ()))
    doors = getattr(server, 'doors', {})
    for wid in ids:
        if wid == target_id:
            continue  # A box's OWN collider must not block its interaction.
        entity = world.entities.get(wid)
        if entity is None or getattr(entity, 'health', 0) <= 0 or getattr(entity, 'kind', '') != 'piece':
            continue
        kind = shape(entity.prefab)
        if kind is None or kind == 'stairs':
            continue
        if kind in ('door','gate') and doors.get(wid, False):
            continue
        ex, ey, ez = entity.position
        if min(abs(ex-a[0]), abs(ex-b[0])) > 8 or min(abs(ez-a[2]), abs(ez-b[2])) > 8:
            continue
        if ey < min(a[1],b[1])-5 or ey > max(a[1],b[1])+5:
            continue
        if evidence(entity,a,b):
            return True
    return False

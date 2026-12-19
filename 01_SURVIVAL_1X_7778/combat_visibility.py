"""Server-side bullet/LOS obstruction for all five REVOKED game modes.

Uses the authoritative world terrain heightmap, indexed constructed pieces and
Unity-prefab colliders extracted from the supplied APK. The caller supplies only
server-owned positions. All weapon-mode restrictions are separate from LOS.
"""
from __future__ import annotations

import math
import time

from construction_guard import (
    DEFAULTS, DIMENSIONS, _tri_hits, local, native_geometry, shape,
    sweep_interval,
)


def _finite_point(p):
    try:
        point = tuple(float(p[i]) for i in range(3))
        return point if all(math.isfinite(v) for v in point) else None
    except (IndexError, ValueError, TypeError, OverflowError):
        return None


def terrain_between(world, a, b):
    """Detect hills and under-map shots, including 1.5m terrain grid ridges.

    Check endpoints as well as the swept path; sample at quarter-texel spacing.
    """
    terrain = getattr(world, 'terrain', None)
    if terrain is None:
        return False
    a = _finite_point(a)
    b = _finite_point(b)
    if a is None or b is None:
        return True
    dist = math.dist(a, b)
    if dist < 1e-6:
        return False
    dx, dy, dz = (b[i] - a[i] for i in range(3))
    steps = max(2, int(math.ceil(dist / .375)))
    # Stop very near the actor and victim, otherwise their feet and terrain
    # interpolation can spuriously block a legitimate shot from a slope.
    edge = min(.045 / dist, .08)
    threshold = .10  # at least 10cm below the ground to count as obstruction
    height = terrain.height
    for i in range(steps + 1):
        t = i / steps
        if 0 < i < steps and (t <= edge or t >= 1.0 - edge):
            continue
        x, y, z = a[0] + t * dx, a[1] + t * dy, a[2] + t * dz
        if height(x, z) > y + threshold:
            return True
    return False


def _ids_on_segment(index, a, b, unit, spacing, expand=1):
    """Visit a constant-width indexed corridor, never scan the whole world."""
    ids = set()
    dx, dz = b[0] - a[0], b[2] - a[2]
    distance = math.hypot(dx, dz)
    steps = max(1, int(math.ceil(distance / spacing)))
    visited = set()
    for i in range(steps + 1):
        t = i / steps
        ix = math.floor((a[0] + dx * t) / unit)
        iz = math.floor((a[2] + dz * t) / unit)
        for xx in range(ix - expand, ix + expand + 1):
            for zz in range(iz - expand, iz + expand + 1):
                key = (xx, zz)
                if key in visited:
                    continue
                visited.add(key)
                ids.update(index.get(key, ()))
    return ids


def _native_hit(entity, a, b):
    """Any interior line/triangle collision blocks a bullet.

    No two-surface requirement: even a zero-thickness MeshCollider surface
    is an obstacle for a bullet, unlike the *player noclip kick* detector.
    """
    try:
        solids = native_geometry(entity.prefab)
        if not solids:
            return None
        rotation = getattr(entity, 'rot', None)
        if rotation is not None and len(rotation) == 4:
            if abs(float(rotation[0])) > .015 or abs(float(rotation[2])) > .015:
                return None  # server's yaw-only transform cannot place tilted meshes
        p = local(entity, a)
        q = local(entity, b)
        for solid in solids:
            if solid['type'] == 'box':
                limits = sweep_interval(p, q, solid['min'], solid['max'])
                if limits and limits[1] - limits[0] > 1e-6:
                    return True
            elif solid['type'] == 'mesh':
                bounds = solid['bounds']
                if sweep_interval(p, q, bounds['min'], bounds['max']) is None:
                    continue
                if _tri_hits(p, q, solid):
                    return True
        return False
    except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        return None


def _approx_solid_hit(entity, a, b):
    """Legacy fallback for definite *solid* prefabs without decoded meshes.

    Apertures, stairs and other unknown geometries cannot be represented by
    an enclosing cuboid: leave them alone instead of blocking real openings.
    """
    category = shape(entity.prefab)
    if category in (None, 'stairs', 'aperture'):
        return False
    try:
        start, end = local(entity, a), local(entity, b)
        hx, hz, base, height = DIMENSIONS.get(category, DEFAULTS[category])
        if category in ('foundation', 'floor', 'roof'):
            lo, hi = (-hx + .035, base + .015, -hz + .035), (hx - .035, base + height - .015, hz - .035)
        else:
            lo, hi = (-hx + .035, base + .04, -hz + .015), (hx - .035, base + height - .04, hz - .015)
        iv = sweep_interval(start, end, lo, hi)
        return bool(iv and iv[1] - iv[0] > .00001)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _buildings_between(server, world, a, b, ignore):
    cells = getattr(world, 'wall_cells', None)
    if isinstance(cells, dict):
        ids = _ids_on_segment(cells, a, b, 8.0, 5.0, 1)
    else:
        coarse = getattr(world, 'cells', None)
        if not isinstance(coarse, dict): return False
        ids = _ids_on_segment(coarse,a,b,100.,80.,1)
    doors = getattr(server, 'doors', {})
    specials = getattr(server, 'special_ids', ())
    for entity_id in ids:
        if entity_id == ignore or entity_id in specials:
            continue
        obj = world.entities.get(entity_id)
        if obj is None or getattr(obj, 'kind', None) != 'piece' or getattr(obj, 'health', 1) <= 0:
            continue
        category = shape(obj.prefab)
        if category in (None, 'stairs'):
            continue
        if category in ('door', 'gate') and doors.get(entity_id, False):
            continue
        if abs(obj.position[1] - (a[1] + b[1]) / 2) > math.dist(a, b) / 2 + 7:
            continue
        result = _native_hit(obj, a, b)
        if result is None:
            result = _approx_solid_hit(obj, a, b)
        if result:
            return True
    return False


def _cylinder_hit(a, b, base, radius, height):
    """Exact segment interval inside a vertical cylinder (trees/ores only)."""
    dx, dz = b[0] - a[0], b[2] - a[2]
    px, pz = a[0] - base[0], a[2] - base[2]
    coeff = dx * dx + dz * dz
    if coeff < 1e-8:
        if px * px + pz * pz >= radius * radius:
            return False
        enter, leave = 0., 1.
    else:
        mid = -2 * (px * dx + pz * dz)
        c = px * px + pz * pz - radius * radius
        discr = mid * mid - 4 * coeff * c
        if discr <= 0:
            return False
        sq = math.sqrt(discr)
        enter = max(0., (-mid - sq) / (2 * coeff))
        leave = min(1., (-mid + sq) / (2 * coeff))
    if leave <= enter:
        return False
    dy = b[1] - a[1]
    if abs(dy) < 1e-8:
        return base[1] - .18 < a[1] < base[1] + height
    t0 = (base[1] - .18 - a[1]) / dy
    t1 = (base[1] + height - a[1]) / dy
    return max(enter, min(t0, t1), 0.) + 1e-6 < min(leave, max(t0, t1), 1.)


def _static_between(world, a, b, ignore):
    """Static map collision where the server has trustworthy simple shapes.

    Deliberately don't fill city building bounding rectangles; scene meshes
    outside the provided APK extraction aren't available for safe decisions.
    """
    cells = getattr(world, 'cells', None)
    if not isinstance(cells, dict):
        return False
    ids = _ids_on_segment(cells, a, b, 100.0, 80.0, 1)
    for entity_id in ids:
        if entity_id == ignore:
            continue
        obj = world.entities.get(entity_id)
        if obj is None or getattr(obj, 'health', 1) <= 0:
            continue
        kind = obj.kind
        if kind == 'tree':
            radius, height = .62, 12.
        elif kind == 'ore':
            radius, height = 1.15, 2.8
        elif kind == 'barrel':
            radius, height = .52, 1.4
        else:
            continue
        if _cylinder_hit(a, b, obj.position, radius, height):
            return True
    return False


def _manual_between(server, a, b):
    """Optional manually measured map colliders, not player-learned hit points."""
    for item in getattr(server, 'colliders', ()):
        if not isinstance(item, dict) or 'pos' not in item:
            continue
        base = _finite_point(item['pos'])
        if base is None:
            continue
        try:
            height = float(item['h'])
            if 'r' in item:
                if _cylinder_hit(a, b, base, float(item['r']), height):
                    return True
            elif 'len' in item and 'thick' in item:
                angle = math.radians(float(item.get('yaw', 0)))
                co, si = math.cos(angle), math.sin(angle)
                def relative(p):
                    x, z = p[0] - base[0], p[2] - base[2]
                    return (x * si + z * co, p[1] - base[1], x * co - z * si)
                lo = (-float(item['len'])/2, -.3, -float(item['thick'])/2)
                hi = (float(item['len'])/2, height, float(item['thick'])/2)
                if sweep_interval(relative(a), relative(b), lo, hi):
                    return True
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return False


def blocked(server, src, dst, ignore=None):
    """Every ordinary/HVH bullet must be unobstructed before any damage RPC."""
    a, b = _finite_point(src), _finite_point(dst)
    if a is None or b is None:
        return True
    world = getattr(server, 'world', None)
    if world is None:
        return True  # no loaded authority => no remote damage
    length = math.dist(a, b)
    if not math.isfinite(length) or length > 1500:
        return True
    if length < 1e-6:
        return False
    if terrain_between(world, a, b):
        return True
    # Trim first/last 0.045m for muzzle/target collider imprecision, not enough
    # to skip a wall between actors.
    t = min(.045 / length, .05)
    p = tuple(a[i] + (b[i] - a[i]) * t for i in range(3))
    q = tuple(b[i] - (b[i] - a[i]) * t for i in range(3))
    from static_scene_guard import blocked as scene_blocked
    return (scene_blocked(server, p, q)
            or _buildings_between(server, world, p, q, ignore)
            or _manual_between(server, p, q)
            or _static_between(world, p, q, ignore))

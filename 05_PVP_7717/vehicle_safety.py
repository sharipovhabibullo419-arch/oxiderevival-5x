"""Server-authoritative helicopter movement and wood-foundation relog checks.

Static collision atlas: extracted from the supplied CREATECHEAT.apk (Unity level1).
World anchors must match before any static box is enforced. Meshes without
recovered triangles are *not* treated as filled AABBs.

This module does not invent Unity RPCs or spawn a new object.
"""
from __future__ import annotations

import math
import logging

LOG = logging.getLogger('island')
HULL_RADIUS = 0.55  # Conservative sampled half-extent, NOT exact copter collider.
TERRAIN_CLEARANCE = 0.80
STATIC_SAMPLE_OFFSETS = ((0., 0., 0.), (0., 0.40, 0.), (0.48, 0., 0.),
                         (-0.48, 0., 0.), (0., 0., 0.48), (0., 0., -0.48))


def _finite3(p):
    try:
        q = tuple(float(p[i]) for i in range(3))
        return q if all(math.isfinite(x) for x in q) else None
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _static_boxes(server, a, b):
    try:
        import static_scene_guard as scene
        if not scene._matches_world(server):
            return []
        _atlas, boxes, grid, _ladder = scene._catalog()
        return [(scene, boxes[i]) for i in scene._candidate_ids(grid, a, b)]
    except (OSError, ValueError, KeyError, AttributeError, IndexError, TypeError):
        return []


def _static_collision(server, a, b):
    # First coarse grid lookup; then *exact local oriented BoxCollider* test.
    # Skip boxes where the vehicle already starts inside, allowing it to escape
    # stale server/client state after an upgrade.
    boxes = _static_boxes(server, a, b)
    for scene, box in boxes:
        name = str(box.get('name', '')).lower()
        if any(t in name for t in ('trigger', 'ladder', 'door', 'gate')):
            continue
        for dx, dy, dz in STATIC_SAMPLE_OFFSETS:
            aa = (a[0]+dx, a[1]+dy, a[2]+dz)
            bb = (b[0]+dx, b[1]+dy, b[2]+dz)
            try:
                # Starting inside an object isn't proof of new entry; avoid
                # trapping a vehicle in an existing bad saved position.
                local = scene._local(box, aa)
                c, h = box['center'], box['halfSize']
                if all(abs(local[k]-c[k]) < h[k]-.005 for k in range(3)):
                    continue
                if scene._segment_box(box, aa, bb):
                    return True
            except (ValueError, TypeError, KeyError, IndexError):
                continue
    return False


def _near_pieces(world, a, b):
    # Dynamic constructions use the server's spatial index, never O(world).
    if not getattr(world, 'cell', None) or not getattr(world, 'cells', None):
        return ()
    dx = b[0]-a[0]; dz = b[2]-a[2]
    n = max(1, min(48, math.ceil(math.hypot(dx,dz)/3.0)))
    ids = set()
    for j in range(n+1):
        t = j/n
        x = a[0]+dx*t; z = a[2]+dz*t
        cx, cz = world.cell((x, a[1]+(b[1]-a[1])*t, z))
        for ix in (cx-1,cx,cx+1):
            for iz in (cz-1,cz,cz+1):
                ids.update(world.cells.get((ix, iz), ()))
    return (world.entities.get(i) for i in ids)


def _construction_collision(server, a, b):
    try:
        import construction_guard as guard
    except ImportError:
        return False
    world = getattr(server, 'world', None)
    if world is None:
        return False
    doors = getattr(server, 'doors', {})
    for ent in _near_pieces(world, a, b):
        if ent is None or getattr(ent,'kind',None) != 'piece' or getattr(ent,'health',0) <= 0:
            continue
        kind = guard.shape(getattr(ent, 'prefab', ''))
        if kind is None or kind == 'stairs' or (kind in ('gate','door') and doors.get(ent.net_id, False)):
            continue
        try:
            solids=guard.GEOMETRY.get(guard.prefab_key(ent.prefab))
            for ox, oy, oz in STATIC_SAMPLE_OFFSETS:
                aa = (a[0]+ox,a[1]+oy,a[2]+oz)
                bb = (b[0]+ox,b[1]+oy,b[2]+oz)
                if not solids:
                    # Legacy approximate solids: only known full crossings.
                    if guard.evidence(ent, aa, bb):
                        return True
                    continue
                la,lb=guard.local(ent,aa),guard.local(ent,bb)
                for solid in solids:
                    if solid['type']=='box':
                        mins,maxs=solid['min'],solid['max']
                        interval=guard.sweep_interval(la,lb,mins,maxs)
                        if interval and not all(mins[j]+.005 < la[j] < maxs[j]-.005 for j in range(3)):
                            return True
                    elif solid['type']=='mesh':
                        bd=solid['bounds']
                        if (guard.sweep_interval(la,lb,bd['min'],bd['max'])
                                and guard._tri_hits(la,lb,solid)):
                            return True
        except (KeyError, ValueError, TypeError, AttributeError, IndexError):
            continue
    return False

def _terrain_floor(world, pos):
    terrain = getattr(world, 'terrain', None)
    if terrain is None:
        return None
    x,y,z = pos
    samples = ((0.,0.), (0.45,0.), (-0.45,0.), (0.,0.45), (0.,-0.45))
    try:
        vals = [float(terrain.height(x+dx,z+dz)) for dx,dz in samples]
    except (ValueError, IndexError, TypeError, AttributeError):
        return None
    return max(vals)+TERRAIN_CLEARANCE if all(math.isfinite(v) for v in vals) else None


def check_copter_move(server, entity, requested):
    """Return (safe_position, reason). None reason means movement is accepted.

    A rejected sweep returns the server's last accepted position; the caller
    must send an authoritative RpcHeliMove correction to the DRIVER as well as
    observers (the old code only relayed client-supplied values to observers).
    """
    new = _finite3(requested)
    old = _finite3(getattr(entity, 'position', None))
    if old is None:
        return (new or (0., 0., 0.)), 'invalid-previous-position'
    if new is None:
        return old, 'nonfinite-position'
    world = getattr(server, 'world', None)
    if world is None:
        return old, 'world-unavailable'
    # Do not let one malicious/out-of-order vehicle packet trigger a costly
    # world-wide collider sweep. The caller will resynchronize the pilot.
    if math.dist(old, new) > 60.0:
        return old, 'untrusted-vehicle-jump'
    floor = _terrain_floor(world, new)
    if floor is not None and new[1] < floor:
        # If horizontal movement is free, clamp to above terrain instead of
        # teleporting the vehicle back under the mountain.
        corrected = (new[0], floor, new[2])
        if _static_collision(server, old, corrected) or _construction_collision(server,old,corrected):
            return old, 'terrain-and-building'
        return corrected, 'below-terrain'
    if _static_collision(server, old, new):
        return old, 'static-box-collision'
    if _construction_collision(server, old, new):
        return old, 'constructed-piece-collision'
    return new, None


def _static_support_height(server, x, y, z):
    top = float('-inf')
    for scene, box in _static_boxes(server, (x,y,z),(x,y,z)):
        try:
            inv = box['inverse']
            # Horizontal upper BoxCollider face only, not the side of a wall.
            if abs(inv[3]) > .055 or abs(inv[5]) > .055:
                continue
            v = scene._local(box, (x, y, z))
            c,h = box['center'],box['halfSize']
            if abs(v[0]-c[0])>max(.01,h[0]-.05) or abs(v[2]-c[2])>max(.01,h[2]-.05):
                continue
            height = box['aabbMax'][1] + TERRAIN_CLEARANCE
            if height <= y+.12:
                top = max(top, height)
        except (ValueError,TypeError,KeyError,IndexError):
            continue
    return top


def vehicle_landing_height(server, entity, x, y, z, terrain_y):
    """Terrain plus verified box roofs and nearby constructed floors.

    Applied only during server-driven falling after the pilot exits. An
    unknown MeshCollider roof is NOT considered a filled rectangle.
    """
    ground = float(terrain_y) + TERRAIN_CLEARANCE
    ground = max(ground, _static_support_height(server,x,y,z))
    world = getattr(server,'world',None)
    if world is not None:
        try:
            import construction_guard as guard
            for ent in _near_pieces(world,(x,y,z),(x,y,z)):
                if ent is None or getattr(ent,'kind',None)!='piece' or getattr(ent,'health',0)<=0:
                    continue
                k=guard.shape(getattr(ent,'prefab',''))
                if k not in ('foundation','floor','roof'):
                    continue
                # Only simple, horizontal saved construction. Do not invent
                # physical triangles for an opening or an inclined roof.
                if k=='roof':
                    continue
                local = guard.local(ent,(x,y,z))
                if abs(local[0])>=1.30 or abs(local[2])>=1.30:
                    continue
                roof_y=float(ent.position[1])+(0.45 if k=='foundation' else 2.8)
                roof_y+=TERRAIN_CLEARANCE
                if roof_y<=y+.12: ground=max(ground,roof_y)
        except (AttributeError,ValueError,TypeError,ImportError):
            pass
    return ground


def below_wooden_foundation(server, pos):
    """True only for a live, wooden, server-placed foundation overhead.

    Spawn reset happens on login only. Inventory, armor and account remain
    untouched; no repetitive position forcing after a normal relog.
    """
    q=_finite3(pos);world=getattr(server,'world',None)
    if q is None or world is None:
        return False
    try:
        import construction_guard as guard
        for ent in _near_pieces(world,q,q):
            if ent is None or getattr(ent,'kind',None)!='piece' or getattr(ent,'health',0)<=0:
                continue
            name=str(getattr(ent,'prefab','')).lower()
            if 'foundation' not in name:
                continue
            if not ('wood' in name or name.endswith('foundation.prefab')):
                continue
            # Wood building grade 1; don't reset under stone/metal upgrades.
            hp_fn = getattr(server,'piece_hp_entry',None)
            if callable(hp_fn):
                hp=hp_fn(ent.net_id)
                if len(hp)>=3 and hp[2] > 1:
                    continue
            local=guard.local(ent,q)
            if abs(local[0])>1.35 or abs(local[2])>1.35:
                continue
            # 0.12m gap beneath foundation top; a player standing on top
            # must NOT be moved, even with small physics position jitter.
            if -3.6 <= local[1] <= 0.15:
                return True
    except (AttributeError, ValueError, TypeError, ImportError, KeyError, IndexError):
        LOG.exception('FOUNDATION relog check failed')
    return False

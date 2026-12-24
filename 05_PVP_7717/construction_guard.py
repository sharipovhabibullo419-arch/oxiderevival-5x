"""Server-side anti-noclip for construction, backed by Unity 2021 APK geometry.

Exact mesh triangles and BoxCollider sizes are loaded from CREATECHEAT.apk's
serialized native assets. The *world transform* is provided by the Python
server and can differ from the original Unity prefab until tested in game.
The check is intentionally conservative: a single brush/contact does not
establish wallhack. Only demonstrated interior crossings produce evidence.
"""
from __future__ import annotations
import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIMENSIONS_PATH = ROOT / 'collider_dimensions.json'
GEOMETRY_PATH = ROOT / 'collider_geometry_apk.json'
DEFAULTS = {
    'wall': (1.48, 0.14, -0.05, 3.00),
    'door': (0.68, 0.13, 0.05, 2.32),
    'gate': (2.15, 0.18, -0.08, 3.15),
    'high_wall': (2.15, 0.22, -0.10, 3.80),
    'foundation': (1.48, 1.48, -0.60, 0.38),
    'floor': (1.48, 1.48, 2.68, 0.25),
    'roof': (1.48, 1.48, 2.65, 0.22),
}
try:
    DIMENSIONS = {k: tuple(map(float, v)) for k, v in json.loads(DIMENSIONS_PATH.read_text()).items()
                  if k in DEFAULTS and len(v) == 4}
except (ValueError, OSError, TypeError):
    DIMENSIONS = {}
try:
    _load = json.loads(GEOMETRY_PATH.read_text(encoding='utf8'))
    GEOMETRY = {k.lower(): v['solid'] for k, v in _load['prefabs'].items() if v.get('solid')}
except (OSError, ValueError, KeyError, TypeError):
    GEOMETRY = {}


def prefab_key(prefab):
    return str(prefab or '').replace('\\', '/').lower()


def shape(prefab):
    low = prefab_key(prefab)
    if low in GEOMETRY:
        if 'doorway_' in low or 'window_' in low: return 'aperture'
        if 'stairs' in low: return 'stairs'
        if 'door_' in low: return 'door'
        if 'gate' in low: return 'gate'
        if 'foundation' in low: return 'foundation'
        if 'floor_' in low: return 'floor'
        if 'high_wooden_wall' in low: return 'high_wall'
        if 'wall' in low: return 'wall'
    # No native geometry for these, and a fake filled rectangle would
    # punish legitimate travel through door/window openings and stairs.
    if any(s in low for s in ('doorway','window','ladder','stairs','stair','ramp')):
        return None
    if 'gate' in low:return 'gate'
    if 'door_' in low or '/door.' in low:return 'door'
    if 'foundation' in low:return 'foundation'
    if '/floor_' in low or '/ceiling_' in low or 'ceiling.' in low:return 'floor'
    if '/roof_' in low or '/roof.' in low:return 'roof'
    if 'high_wooden_wall' in low:return 'high_wall'
    if 'wall' in low:return 'wall'
    return None


def local(ent, pos):
    # Existing world placements use a Y yaw in degrees. Non-construction
    # full quaternion rotations must be validated before using them for kicks.
    angle = math.radians(float(getattr(ent, 'yaw', 0.0)))
    co, si = math.cos(angle), math.sin(angle)
    x = pos[0] - ent.position[0]
    z = pos[2] - ent.position[2]
    scale = float(getattr(ent, 'scale', 1) or 1)
    if not 0.05 <= scale <= 30 or not math.isfinite(scale):scale=1.0
    return ((x*co-z*si)/scale, (pos[1]-ent.position[1])/scale, (x*si+z*co)/scale)


def sweep_interval(a, b, mins, maxs):
    """Slab interval; endpoints may be outside, so jumps cannot skip a box."""
    enter, leave=0.0,1.0
    for i in range(3):
        delta=b[i]-a[i]
        if abs(delta)<1e-9:
            if a[i]<mins[i] or a[i]>maxs[i]:return None
            continue
        lo=(mins[i]-a[i])/delta;hi=(maxs[i]-a[i])/delta
        enter=max(enter,min(lo,hi));leave=min(leave,max(lo,hi))
        if leave < enter:return None
    return (enter,leave)


def _exact_box_cross(a, b, box, kind):
    mins,maxs=box['min'],box['max']
    # A centre that starts on a boundary or merely slides along a face
    # is not proof of noclip. Use a guard margin across the solid axis.
    axis=1 if kind in ('foundation','floor','roof') else 2
    pad=.12 if axis==2 else .18
    if not ((a[axis] < mins[axis]-pad and b[axis] > maxs[axis]+pad) or
            (b[axis] < mins[axis]-pad and a[axis] > maxs[axis]+pad)):
        return None
    # Avoid catching motion touching the narrow side of a door/wall.
    other=[v for v in range(3) if v != axis]
    inset=.05
    lower=list(mins);upper=list(maxs)
    for k in other:
        if kind=='gate' and k==0:
            # Two gate leaves meet in a hairline seam. The player capsule
            # cannot physically fit through it, despite the root boxes not
            # quite touching at the floating-point level.
            lower[k]-=.12;upper[k]+=.12
        elif upper[k]-lower[k] > .22:
            lower[k]+=inset;upper[k]-=inset
    interval=sweep_interval(a,b,lower,upper)
    if interval and interval[1]-interval[0] > .0001:return interval
    return None


def _tri_hits(a,b,mesh):
    # Möller–Trumbore segment/triangle intersections; no extra dependency on VPS.
    verts=mesh['vertices'];indices=mesh['indices']
    d=tuple(b[i]-a[i] for i in range(3));hits=[]
    for i in range(0,len(indices),3):
        v0,v1,v2=(verts[indices[i]], verts[indices[i+1]], verts[indices[i+2]])
        e1=(v1[0]-v0[0],v1[1]-v0[1],v1[2]-v0[2])
        e2=(v2[0]-v0[0],v2[1]-v0[1],v2[2]-v0[2])
        p=(d[1]*e2[2]-d[2]*e2[1],d[2]*e2[0]-d[0]*e2[2],d[0]*e2[1]-d[1]*e2[0])
        det=e1[0]*p[0]+e1[1]*p[1]+e1[2]*p[2]
        if abs(det)<1e-9:continue
        inv=1.0/det
        s=(a[0]-v0[0],a[1]-v0[1],a[2]-v0[2])
        u=(s[0]*p[0]+s[1]*p[1]+s[2]*p[2])*inv
        if not -1e-7 <= u <= 1.0000001:continue
        q=(s[1]*e1[2]-s[2]*e1[1],s[2]*e1[0]-s[0]*e1[2],s[0]*e1[1]-s[1]*e1[0])
        v=(d[0]*q[0]+d[1]*q[1]+d[2]*q[2])*inv
        if v < -1e-7 or u+v>1.0000001:continue
        t=(e2[0]*q[0]+e2[1]*q[1]+e2[2]*q[2])*inv
        if .0001 < t < .9999:hits.append(t)
    hits.sort()
    unique=[]
    for t in hits:
        if not unique or abs(t-unique[-1])>.0005:unique.append(t)
    return unique


def _mesh_cross(a,b,mesh,kind):
    lo=mesh['bounds']['min'];hi=mesh['bounds']['max']
    # Broad phase only; never treat the enclosing AABB as solid.
    if sweep_interval(a,b,lo,hi) is None:return None
    hits=_tri_hits(a,b,mesh)
    # Closed solid: distinct entry AND exit surface intersections (not a graze).
    if len(hits)>=2:
        distance=math.dist(a,b)
        if (hits[-1]-hits[0])*distance >= .025:
            return hits[0],hits[-1]
    return None


def evidence(ent, a, b):
    kind=shape(ent.prefab)
    if kind is None or kind=='stairs':return None
    a=local(ent,a);b=local(ent,b)
    mesh_set=GEOMETRY.get(prefab_key(ent.prefab))
    if mesh_set:
        # The player network position is not guaranteed to be the centre of
        # the capsule. Sampling its midline improves wall/door reliability.
        # Do not use offset sampling for floors; standing on a floor is legal.
        offsets=(0.,-.45,.45) if kind in ('wall','high_wall','door','gate','aperture') else (0.,)
        for dy in offsets:
            aa=(a[0],a[1]+dy,a[2]);bb=(b[0],b[1]+dy,b[2])
            for box in mesh_set:
                if box['type']=='box':
                    found=_exact_box_cross(aa,bb,box,kind)
                else:
                    found=_mesh_cross(aa,bb,box,kind)
                if found:return kind,found
        return None  # Never fall back to a filled rectangle over a real aperture.
    # For unrecognized server prefabs conservative, legacy approximate shape.
    hx,hz,base,height=DIMENSIONS.get(kind,DEFAULTS[kind])
    inset=.22 if kind in ('wall','door','gate','high_wall') else .33
    if kind in ('foundation','floor','roof'):
        if not ((a[1]>base+height+.2 and b[1]<base-.2) or
                (b[1]>base+height+.2 and a[1]<base-.2)):return None
        lower=(-hx+inset,base,-hz+inset);upper=(hx-inset,base+height,hz-inset)
    else:
        limit=hz+.25
        if not ((a[2]<-limit and b[2]>limit) or (a[2]>limit and b[2]<-limit)):return None
        lower=(-hx+inset,base-.08,-hz);upper=(hx-inset,base+height-.16,hz)
    interval=sweep_interval(a,b,lower,upper)
    if interval and interval[1]-interval[0]>.0001:return kind,interval
    return None


def wall_side(ent,p,kind):
    """Track an independent approach from a safe side across many small ticks."""
    xyz=local(ent,p)
    if kind in ('foundation','floor','roof'):axis=1
    else:axis=2
    solids=GEOMETRY.get(prefab_key(ent.prefab))
    if solids:
        minv=min(x['min'][axis] if x['type']=='box' else x['bounds']['min'][axis] for x in solids)
        maxv=max(x['max'][axis] if x['type']=='box' else x['bounds']['max'][axis] for x in solids)
        margin=.14
    else:
        hx,hz,base,height=DIMENSIONS.get(kind,DEFAULTS[kind]);minv,maxv=(-hz,hz) if axis==2 else (base,base+height)
        margin=.25
    return -1 if xyz[axis]<minv-margin else 1 if xyz[axis]>maxv+margin else 0


def crossing(session,a,b,now):
    server=getattr(session,'server',None);world=getattr(server,'world',None)
    if world is None or not hasattr(world,'wall_cells'):return None
    try:dist=math.dist(a,b)
    except (TypeError,ValueError):return None
    if not .001<dist<=60 or not math.isfinite(dist):return None
    if now < getattr(session,'_ac_authorized_teleport_until',0.):return None
    if now < getattr(session,'_ac_grace',0.):return None
    pad=6.
    x0=math.floor((min(a[0],b[0])-pad)/8);x1=math.floor((max(a[0],b[0])+pad)/8)
    z0=math.floor((min(a[2],b[2])-pad)/8);z1=math.floor((max(a[2],b[2])+pad)/8)
    epoch=getattr(world,'wall_index_epoch',0)
    key=(x0,x1,z0,z1,epoch)
    cache=getattr(session,'_ac_guard_candidates',None)
    if cache is not None and cache[0]==key:ids=cache[1]
    else:
        ids=set()
        for cx in range(x0,x1+1):
            for cz in range(z0,z1+1):ids.update(world.wall_cells.get((cx,cz),()))
        session._ac_guard_candidates=(key,ids)
    doors=getattr(server,'doors',{});last=getattr(server,'door_last',{})
    for net_id in ids:
        ent=world.entities.get(net_id)
        if ent is None or getattr(ent,'health',0)<=0 or getattr(ent,'kind',None)!='piece':continue
        kind=shape(ent.prefab)
        if kind is None or kind=='stairs':continue
        if kind in ('door','gate') and (doors.get(net_id,False) or now-last.get(net_id,-1e9)<1.5):continue
        if (abs(ent.position[0]-a[0])>dist+6 or abs(ent.position[2]-a[2])>dist+6
                or abs(ent.position[1]-a[1])>dist+7):continue
        ev=evidence(ent,a,b)
        if ev:return net_id,ent,ev[0]
    return None


# APK-derived collider geometry is authoritative only when the prefab can be
# identified unambiguously. Unknown variants must NEVER escalate to a kick on
# the basis of a guessed enclosing rectangle.
_NATIVE_SHORT = {}
for _path in GEOMETRY:
    _short = _path.rsplit('/', 1)[-1].removesuffix('.prefab')
    if _short in _NATIVE_SHORT and _NATIVE_SHORT[_short] != _path:
        _NATIVE_SHORT[_short] = None
    elif _short not in _NATIVE_SHORT:
        _NATIVE_SHORT[_short] = _path


def native_geometry(prefab):
    name = prefab_key(prefab).removesuffix('(clone)')
    solids = GEOMETRY.get(name)
    if solids is not None:
        return solids
    short = name.rsplit('/', 1)[-1].removesuffix('.prefab')
    alias = _NATIVE_SHORT.get(short)
    return GEOMETRY.get(alias) if alias is not None else None


def _strict_bounds(obj):
    if obj['type'] == 'box':
        return obj['min'], obj['max']
    return obj['bounds']['min'], obj['bounds']['max']


def _deep_native(obj, point, kind):
    """Point centre decisively *inside* the actual solid, not touching its face.

    The position sent by the client is the player's root/feet, NOT the edge
    of their capsule. Deliberately don't expand colliders by capsule radius:
    doing that is what produced wallhack kicks while standing beside a wall.
    """
    lo, hi = _strict_bounds(obj)
    axis = 1 if kind in ('foundation', 'floor', 'roof') else 2
    margins = [0.16, 0.24, 0.018]
    if kind in ('foundation', 'floor', 'roof'):
        margins = [0.16, 0.16, 0.16]
    # Narrow genuine box colliders (doors) need a proportional, nonzero inset.
    for i in range(3):
        margins[i] = min(margins[i], (hi[i] - lo[i]) * 0.31)
        if not lo[i] + margins[i] < point[i] < hi[i] - margins[i]:
            return False
    if obj['type'] == 'box':
        return True
    # Triangle parity against two opposed rays. No AABB-as-wall approximation:
    # door/window holes remain traversable, even though their *bounds* overlap.
    # The closest hit on both rays must lie strictly beyond the face inset.
    p = point
    for direction in (-1, 1):
        end = list(p)
        end[axis] = (lo[axis] - 2.0) if direction < 0 else (hi[axis] + 2.0)
        # Tiny offset on another axis avoids sampling a triangle shared edge.
        # Do not alter p: inside/outside still corresponds to the true position.
        if axis == 2:
            end[0] += 0.000031
        else:
            end[2] += 0.000031
        hits = _tri_hits(p, end, obj)
        if len(hits) % 2 != 1:
            return False
        ray_length = math.dist(p, end)
        if not hits or hits[0] * ray_length <= margins[axis] + 0.002:
            return False
    return True


def _vertical_mid_cross(solid, start, finish, kind, state, key):
    """Two-sided entry across a real vertical collider, including thin shells.

    Keep an approach only while inside this collider's bounds. Confirm the
    actual interior at the crossed mid-plane (not the enclosing rectangle).
    Starting embedded or leaving by an edge is not sufficient evidence.
    """
    lo, hi = _strict_bounds(solid)
    z0, z1 = start[2], finish[2]
    dz = z1 - z0
    def in_bounds(p):
        return all(lo[j] <= p[j] <= hi[j] for j in range(3))
    side = state.get(key) if state is not None else None
    if not in_bounds(start):
        side = None
        if state is not None: state.pop(key, None)
    if abs(dz) < 1e-9:
        if state is not None and not in_bounds(finish): state.pop(key, None)
        return False
    # Establish the actual entry face, not an inferred side from a shallow
    # sample which may already be inside the thin solid.
    if side is None:
        if z0 <= lo[2] and dz > 0: face, approach = lo[2], -1
        elif z0 >= hi[2] and dz < 0: face, approach = hi[2], 1
        else: face, approach = None, None
        if face is not None:
            t = (face-z0)/dz
            if 0 <= t <= 1:
                x = start[0]+(finish[0]-start[0])*t
                y = start[1]+(finish[1]-start[1])*t
                if lo[0] < x < hi[0] and lo[1] < y < hi[1]:
                    side = approach
    if side is not None:
        mid = (lo[2]+hi[2])*.5
        # Exact centre intersection is invariant under reversal of direction.
        # A native mesh still needs two-sided interior proof at that point.
        if ((side == -1 and z0 <= mid < z1) or
                (side == 1 and z1 < mid <= z0)):
            t=(mid-z0)/dz
            point=tuple(start[j]+(finish[j]-start[j])*t for j in range(3))
            if _deep_native(solid,point,kind):
                return True
        if state is not None:
            if in_bounds(finish): state[key]=side
            else: state.pop(key,None)
    return False


def verified_intrusion(ent, a, b, entry_state=None):
    """Confirm entry at HALF the *real* solid depth, or a complete crossing.

    `entry_state` is owned by one player and one piece; it is updated only
    while the player is truly INSIDE the same native collider. This allows
    centimetre-sized movement packets to be detected without remembering a
    wall side across a normal walk around the end of a building.

    Contact, sliding, standing on the top and moving OUT of a solid are never
    enough to justify a kick. Unknown/approximate collider shapes never
    produce kick evidence.
    """
    kind = shape(ent.prefab)
    solids = native_geometry(ent.prefab)
    if not solids or kind is None or kind == 'stairs':
        return None
    quat = getattr(ent, 'rot', None)
    if quat is not None and len(quat) == 4:
        try:
            if abs(float(quat[0])) > 0.015 or abs(float(quat[2])) > 0.015:
                return None
        except (ValueError, TypeError):
            return None
    pa, pb = local(ent, a), local(ent, b)
    if not all(math.isfinite(x) for x in pa + pb):
        return None
    samples = ((0.0, 0.40) if kind == 'aperture' else
               (0.40, 0.95, 1.35) if kind not in ('foundation', 'floor', 'roof') else (0.0,))
    axis = 1 if kind in ('foundation', 'floor', 'roof') else 2
    # For an aperture the native root-centre ray must cross real mesh triangles,
    # not a head-height sample that catches the lintel during normal entry.
    if kind == 'aperture':
        for solid in solids:
            if solid['type']=='mesh' and _mesh_cross(pa,pb,solid,kind):
                return ('native-cross',kind)
    for sample_index, dy in enumerate(samples):
        start = (pa[0], pa[1] + dy, pa[2])
        finish = (pb[0], pb[1] + dy, pb[2])
        for solid_index, solid in enumerate(solids):
            lower, upper = _strict_bounds(solid)
            state_key = (solid_index, sample_index)
            if kind in ('wall','high_wall','door','gate'):
                if _vertical_mid_cross(solid,start,finish,kind,entry_state,
                                       ('mid',solid_index,sample_index)):
                    return ('native-mid-cross',kind)
            # Contact or tangential movement is not an intrusion. Clear an
            # old approach if the player has since slid out past an edge.
            if abs(finish[axis] - start[axis]) < 0.001:
                if entry_state is not None and not _deep_native(solid, finish, kind):
                    entry_state.pop(state_key, None)
                continue
            thin_horizontal = kind in ('floor', 'roof') and upper[1] - lower[1] < 0.35
            if thin_horizontal:
                # For native thin floors, DO NOT count standing/landing on the
                # upper surface as noclip. Track entrance *from below* through
                # consecutive 1cm packets; only root penetration past midplane
                # is sufficient to kick. Top-down needs a complete traversal.
                core_xz = (lower[0]+.15 < (start[0]+finish[0])*.5 < upper[0]-.15 and
                           lower[2]+.15 < (start[2]+finish[2])*.5 < upper[2]-.15)
                if not core_xz:
                    if entry_state is not None:entry_state.pop(state_key,None)
                    continue
                mid=(lower[1]+upper[1])*.5
                prev_side=entry_state.get(state_key) if entry_state is not None else None
                rising=finish[1]>start[1]+.0005
                falling=finish[1]<start[1]-.0005
                inside_finish=(_deep_native(solid,finish,kind)
                               if lower[1]<finish[1]<upper[1] else False)
                if rising:
                    # Starting entirely below and moving through the solid in
                    # one packet, or slowly rising from its actual lower face.
                    if (start[1]<lower[1]-.08 and finish[1]>upper[1]+.08):
                        return ('native-ceiling-through',kind)
                    if (prev_side==-1 and finish[1]>upper[1]+.04):
                        return ('native-ceiling-through',kind)
                    if (inside_finish and finish[1]>=mid+.004 and
                            (prev_side==-1 or start[1]<lower[1]-.008)):
                        return ('native-ceiling-half',kind)
                    if (inside_finish or (prev_side is None and start[1]<lower[1]-.015)) and finish[1]<mid+.004:
                        if entry_state is not None:entry_state[state_key]=-1
                    elif finish[1]<lower[1]-.10 or finish[1]>upper[1]+.1:
                        if entry_state is not None:entry_state.pop(state_key,None)
                    continue
                if falling:
                    # Feet may settle ~centimetres into a floor during normal
                    # landing. Only crossing its opposite (lower) face is bad.
                    if start[1]>upper[1]+.08 and finish[1]<lower[1]-.08:
                        return ('native-floor-through',kind)
                    if prev_side==1 and finish[1]<lower[1]-.08:
                        return ('native-floor-through',kind)
                    if (inside_finish or (prev_side is None and start[1]>upper[1]+.015)) and finish[1]>lower[1]-.04:
                        if entry_state is not None:entry_state[state_key]=1
                    elif finish[1]>upper[1]+.10 or finish[1]<lower[1]-.10:
                        if entry_state is not None:entry_state.pop(state_key,None)
                    continue
                if entry_state is not None and not (lower[1]-.02<=finish[1]<=upper[1]+.02):
                    entry_state.pop(state_key,None)
                continue

            if sweep_interval(start, finish, lower, upper) is None:
                if entry_state is not None:
                    entry_state.pop(state_key, None)
                continue
            before = _deep_native(solid, start, kind)
            after = _deep_native(solid, finish, kind)
            middle = (lower[axis] + upper[axis]) * .5
            margin = min(0.008, (upper[axis] - lower[axis]) * .08)
            side = entry_state.get(state_key) if entry_state is not None else None
            # A validated entry side only persists while travelling INSIDE
            # this exact solid; walking round the end clears it automatically.
            if side is not None:
                if side < 0 and (after and finish[axis] >= middle + margin
                                 and finish[axis] > start[axis]):
                    return ('native-half', kind)
                if side > 0 and (after and finish[axis] <= middle - margin
                                 and finish[axis] < start[axis]):
                    return ('native-half', kind)
                if not after:
                    # If the player jumped from inside to OUTSIDE the far face,
                    # the packet still demonstrates full traversal.
                    if side < 0 and finish[axis] > upper[axis] + .01:
                        return ('native-cross', kind)
                    if side > 0 and finish[axis] < lower[axis] - .01:
                        return ('native-cross', kind)
                    entry_state.pop(state_key, None)
            if not before and after:
                approach = -1 if start[axis] < middle else 1
                # A player exiting a collider is not an entry.
                moving_inward = ((approach < 0 and finish[axis] > start[axis]) or
                                 (approach > 0 and finish[axis] < start[axis]))
                if moving_inward:
                    if (approach < 0 and finish[axis] >= middle + margin or
                            approach > 0 and finish[axis] <= middle - margin):
                        return ('native-half', kind)
                    if entry_state is not None:
                        entry_state[state_key] = approach
                continue
            if before or after:
                # An untracked player already embedded by an object placement
                # must be able to leave without a false kick.
                continue
            if solid['type'] == 'mesh':
                hits = _tri_hits(start, finish, solid)
                if len(hits) < 2:
                    continue
                for i in range(0, len(hits) - 1, 2):
                    mid_t = (hits[i] + hits[i + 1]) * .5
                    mid = tuple(start[j] + (finish[j] - start[j]) * mid_t for j in range(3))
                    if _deep_native(solid, mid, kind):
                        return ('native-cross', kind)
            else:
                core_lo = [lower[j] + min((0.16 if j != 2 else 0.018),
                              (upper[j] - lower[j]) * .31) for j in range(3)]
                core_hi = [upper[j] - (core_lo[j] - lower[j]) for j in range(3)]
                interval = sweep_interval(start, finish, core_lo, core_hi)
                if interval and interval[1] - interval[0] > .0001:
                    return ('native-cross', kind)
    return None

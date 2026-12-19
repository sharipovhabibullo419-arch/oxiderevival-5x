"""Verified Unity world-space BoxCollider segment tests + conservative support.

Generated from CREATECHEAT.apk level1 Transform parent hierarchy. Do not infer
MeshCollider triangles from their bounding boxes or fake room-sized colliders.
All computations use stdlib; runs on Python 3.14t and older Python 3 versions.
"""
from __future__ import annotations
import json
import math
import time
from functools import lru_cache
from pathlib import Path

CELL = 16.0


def _point(p):
    try:
        v = (float(p[0]), float(p[1]), float(p[2]))
        return v if all(math.isfinite(n) for n in v) else None
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


@lru_cache(maxsize=1)
def _catalog():
    p = Path(__file__).with_name('static_scene_world_obb.json')
    obj = json.loads(p.read_text(encoding='utf-8'))
    if obj.get('format') != 'revoked.apk.world-box-colliders.v1':
        raise ValueError('Incompatible world collider catalog')
    boxes = obj['boxes']
    grid = {}
    for i, box in enumerate(boxes):
        lo, hi = box['aabbMin'], box['aabbMax']
        # Border proxies / very big collider volumes would create false hits
        # and huge indices. The verified atlas already filters them; be safe.
        if max(hi[j]-lo[j] for j in range(3)) >= 70:
            continue
        # Moving/openable gates cannot be resolved from static scene data.
        name = box['name'].lower()
        if any(k in name for k in ('gate', 'door')):
            continue
        for ix in range(math.floor(lo[0]/CELL), math.floor(hi[0]/CELL)+1):
            for iz in range(math.floor(lo[2]/CELL), math.floor(hi[2]/CELL)+1):
                grid.setdefault((ix,iz),set()).add(i)
    grid = {key: tuple(value) for key,value in grid.items()}
    tower = tuple(box for box in boxes if box['name']=='tower_ladder'
                  and 'Nuclear Power Station' in box.get('hierarchy',''))
    return obj, boxes, grid, tower


def _matches_world(server):
    key='_revoked_scene_box_verified'
    now=time.monotonic()
    if server.__dict__.get(key) is True:
        return True
    if (server.__dict__.get(key) is False and
            now < server.__dict__.get('_revoked_scene_box_retry_at',0.0)):
        return False
    # The world can be created after Session construction on some builds:
    # retry a missing terrain occasionally, never cache a startup failure
    # forever. Positive map identity remains cached for this world session.
    result = False
    try:
        world = getattr(server,'world',None)
        terrain = getattr(world,'terrain',None)
        anchors = _catalog()[0]['terrainAnchorChecks']
        result = terrain is not None and all(
            abs(float(terrain.height(v['x'],v['z']))-float(v['height']))<0.65
            for v in anchors)
    except (AttributeError,ValueError,TypeError,KeyError,IndexError,OverflowError,OSError):
        result=False
    server.__dict__[key] = bool(result)
    if not result:
        server.__dict__['_revoked_scene_box_retry_at']=now+8.0
    return bool(result)


def _candidate_ids(grid, a, b):
    ids=set()
    dx,dz=b[0]-a[0],b[2]-a[2]
    n=max(1,math.ceil(math.hypot(dx,dz)/(CELL*.50)))
    seen=set()
    for k in range(n+1):
        t=k/n
        cx=math.floor((a[0]+t*dx)/CELL)
        cz=math.floor((a[2]+t*dz)/CELL)
        for x in range(cx-1,cx+2):
            for z in range(cz-1,cz+2):
                p=(x,z)
                if p not in seen:
                    seen.add(p)
                    ids.update(grid.get(p,()))
    return ids


def _local(box, point):
    p=box['origin']
    dx,dy,dz=point[0]-p[0],point[1]-p[1],point[2]-p[2]
    i=box['inverse']
    return (i[0]*dx+i[1]*dy+i[2]*dz,
            i[3]*dx+i[4]*dy+i[5]*dz,
            i[6]*dx+i[7]*dy+i[8]*dz)


def _segment_box(box, a, b):
    lo=box['aabbMin']; hi=box['aabbMax']
    # Quick broad-phase test on the world-space AABB.
    for axis in range(3):
        if max(a[axis],b[axis])<lo[axis]-.005 or min(a[axis],b[axis])>hi[axis]+.005:
            return False
    u,v=_local(box,a),_local(box,b)
    c,h=box['center'],box['halfSize']
    low,high=0.0,1.0
    for j in range(3):
        delta=v[j]-u[j]
        start=u[j]-c[j]
        if abs(delta)<1e-12:
            if abs(start)>h[j]+.0001:return False
            continue
        aa=(-h[j]-start)/delta
        bb=( h[j]-start)/delta
        if aa>bb:aa,bb=bb,aa
        low=max(low,aa)
        high=min(high,bb)
        if high<low:return False
    return high >= max(low,0.0) and low <= 1.0


def blocked(server,start,end):
    """True only for a confirmed static world BoxCollider in the same map."""
    a,b=_point(start),_point(end)
    if a is None or b is None:
        return False  # combat_visibility separately rejects malformed coordinates
    if not _matches_world(server):
        return False
    _obj,boxes,grid,_tower=_catalog()
    return any(_segment_box(boxes[i],a,b) for i in _candidate_ids(grid,a,b))


def near_static_support(session, old, pos, dt, state):
    """Conservative static support for fly/jump validation, not rocket geometry.

    Static top platforms are often MeshColliders (unavailable); the *verified*
    17.24m tower ladder positions permit a small top-platform grace. This
    never overrides speedhack, wallhack or server teleport validation.
    """
    server=getattr(session,'server',None)
    a,b=_point(old),_point(pos)
    if a is None or b is None or server is None or not _matches_world(server):
        return False
    _obj, boxes, grid, towers=_catalog()
    if not (0.002<dt<=0.75):
        return False
    horizontal=math.hypot(b[0]-a[0],b[2]-a[2])
    rise=b[1]-a[1]
    # Verified locations of the two native metal ladders of Nuclear tower.
    if state==5 and -.65<=rise<=4.5*dt+.35 and horizontal<=2.8*dt+.25:
        for ladder in towers:
            loc=_local(ladder,b)
            c,h=ladder['center'],ladder['halfSize']
            if (abs(loc[0]-c[0])<=h[0]+.85
                    and abs(loc[2]-c[2])<=h[2]+.85
                    and c[1]-h[1]-.60<=loc[1]<=c[1]+h[1]+1.2):
                return True
    # The upper platform MeshCollider is not decoded. A *small, fixed* zone at
    # the known top height suppresses punitive motion guesses when walking or
    # standing there. This is not a bullet/rocket collider.
    if len(towers)==2 and abs(rise)<=.25 and horizontal<=1.4:
        mx=sum(t['worldCenter'][0] for t in towers)/2
        mz=sum(t['worldCenter'][2] for t in towers)/2
        top=sum(t['aabbMax'][1] for t in towers)/2
        if (math.hypot(b[0]-mx,b[2]-mz)<=14.0
                and -.65<=b[1]-top<=1.40):
            return True
    # Exact box top faces (catwalks, walkable boxes and roofs with a box
    # collider). Do not declare a whole building's enclosing bounds walkable.
    for i in _candidate_ids(grid,b,b):
        box=boxes[i]
        lo,hi=box['aabbMin'],box['aabbMax']
        if not (lo[0]-.35<=b[0]<=hi[0]+.35 and lo[2]-.35<=b[2]<=hi[2]+.35):
            continue
        # Only approximately horizontal top faces.
        inv=box['inverse']
        if abs(inv[3])>.035 or abs(inv[5])>.035:continue
        u=_local(box,b);c=box['center'];h=box['halfSize']
        if (abs(u[0]-c[0])<=h[0]+.30
                and abs(u[2]-c[2])<=h[2]+.30
                and -.30<=u[1]-(c[1]+h[1])<=.85):
            return True
    return False

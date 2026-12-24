"""Physical checks for the REVOKED game server. No client trust for terrain.
Known geometry only; no claims about unrecovered Unity MeshColliders.
"""
import math
import os
import time


def terrain_depth(world, pos):
    terrain = getattr(world, 'terrain', None)
    if terrain is None:
        return None
    try:
        h = float(terrain.height(pos[0], pos[2]))
        return h-pos[1] if math.isfinite(h) else None
    except (ValueError, TypeError, IndexError, AttributeError, OverflowError):
        return None


def player_ground_guard(session, move, now, stalled=False):
    """Rollback physically invalid movement independently of heuristic AC mode.
    A repeated fresh violation kicks, never a single lagged sample.
    """
    if not getattr(session,'spawned',False) or getattr(session,'dead',False) or getattr(session,'respawning',False) or getattr(session,'in_vehicle',False):
        return False
    world = getattr(session.server,'world',None)
    old, new = tuple(session.position), tuple(move['position'])
    depth = terrain_depth(world,new)
    if depth is None or depth <= 1.25:
        return False
    # Saved invalid poses must recover rather than roll back below the terrain.
    old_depth = terrain_depth(world,old)
    safe = old if old_depth is not None and old_depth <= .65 else (new[0],new[1]+depth+.15,new[2])
    session._ac_wall_reject = True
    session._ac_safe_position = session._ac_rollback_position = safe
    if (not stalled and now >= getattr(session,'_ac_grace',0.) and
            now >= getattr(session,'_ac_authorized_teleport_until',0.) and depth >= 2.5):
        strikes=session.__dict__.setdefault('_physical_ground_strikes',[])
        strikes[:]=[t for t in strikes if now-t<=10.]
        if not strikes or now-strikes[-1]>=.75:
            strikes.append(now)
        if len(strikes)>=3:
            session.ac_kick('undermap')
    return True


def static_cross(server, a, b, complete_only=False):
    """Reject a new sweep across a verified map box, not contacts at the surface."""
    import static_scene_guard as scene
    if not scene._matches_world(server): return False
    _,boxes,grid,_=scene._catalog()
    # Feet are allowed on floors; two body samples check actual solid interior.
    for off in (.20,1.0):
        p=(a[0],a[1]+off,a[2]); q=(b[0],b[1]+off,b[2])
        for i in scene._candidate_ids(grid,p,q):
            box=boxes[i]
            name=box['name'].lower()
            if any(k in name for k in ('ladder','trigger','door','gate')): continue
            u,v=scene._local(box,p),scene._local(box,q)
            c,h=box['center'],box['halfSize']
            from construction_guard import sweep_interval
            lo=tuple(c[j]-h[j]+.035 for j in range(3)); hi=tuple(c[j]+h[j]-.035 for j in range(3))
            if any(lo[j]>=hi[j] for j in range(3)):continue
            if all(lo[j]<u[j]<hi[j] for j in range(3)):continue
            iv=sweep_interval(u,v,lo,hi)
            if iv and iv[1]-iv[0]>.0001:
                if not complete_only or (.0001 < iv[0] and iv[1] < .9999): return True
    return False


def player_static_guard(session, move, now, stalled=False):
    if not getattr(session,'spawned',False) or getattr(session,'dead',False) or getattr(session,'respawning',False) or getattr(session,'in_vehicle',False):return False
    if now < getattr(session,'_ac_authorized_teleport_until',0.):return False
    a,b=tuple(session.position),tuple(move['position'])
    distance=math.dist(a,b)
    if distance<.005:return False
    # Long untrusted move can be a delayed packet; rollback without kick.
    if distance>60.:
        session._ac_wall_reject=True
        session._ac_safe_position=session._ac_rollback_position=a
        return True
    # Lag grace changes kick evidence, not solid collision authority.
    # The physical sweep must also cover initial packets and freshly detected
    # network gaps, before the heuristic movement handler sets its grace state.
    lite=os.environ.get('REVOKED_AC_MODE') in ('movement','lite')
    prev=getattr(session,'_lite_last',None) if lite else getattr(session,'_ac_prev',None)
    previous_time=prev if lite else (prev[1] if prev is not None else None)
    untrusted_interval=(previous_time is None or now-previous_time>0.7)
    if (stalled or untrusted_interval or now < getattr(session,'_ac_grace',0.)
            or (lite and now < getattr(session,'_lite_grace_until',0.))):
        from combat_visibility import _ids_on_segment
        from construction_guard import verified_intrusion, shape
        world=getattr(session.server,'world',None)
        cells=getattr(world,'wall_cells',None)
        if isinstance(cells,dict):
            ids=_ids_on_segment(cells,a,b,8.,5.,1)
            entries=session.__dict__.setdefault('_ac_native_entries',{})
            for stale in tuple(entries):
                if stale not in ids: entries.pop(stale,None)
            for nid in ids:
                ent=world.entities.get(nid)
                if ent is None or getattr(ent,'kind',None)!='piece' or getattr(ent,'health',0)<=0:
                    entries.pop(nid,None)
                    continue
                kind=shape(ent.prefab)
                if kind in ('door','gate') and (getattr(session.server,'doors',{}).get(nid,False) or now-getattr(session.server,'door_last',{}).get(nid,-1e10)<1.5):
                    entries.pop(nid,None)
                    continue
                if verified_intrusion(ent,a,b,entries.setdefault(nid,{})):
                    session._ac_wall_reject=True
                    session._ac_safe_position=session._ac_rollback_position=a
                    return True
    if not static_cross(session.server,a,b): return False
    session._ac_wall_reject=True
    session._ac_safe_position=session._ac_rollback_position=a
    # Independently repeated intrusions into verified static colliders warrant a kick.
    # Do not punish timing gaps, respawn grace, or a single collision.
    if not stalled and not untrusted_interval and now>=getattr(session,'_ac_grace',0.) and static_cross(session.server,a,b,complete_only=True):
        hits=session.__dict__.setdefault('_physical_static_strikes',[])
        hits[:]=[t for t in hits if now-t<=10.]
        if not hits or now-hits[-1]>=1.0:hits.append(now)
        if len(hits)>=3:session.ac_kick('wallhack')
    return True


def vehicle_floor(server, entity, x, y, z):
    from world_motion import support_height
    # Both prefabs have collider geometry above their root pivot. Clearance is
    # a conservative pivot tolerance, not a full rigidbody suspension model.
    heli='copter' in str(getattr(entity,'prefab','')).lower()
    return support_height(server,x,y,z)+(.18 if heli else .05)


def vehicle_terrain_cross(server, old, new):
    """Sample the swept route so endpoints alone cannot miss a hill."""
    world=server.world
    length=math.hypot(new[0]-old[0],new[2]-old[2])
    steps=max(1,math.ceil(length/.75))
    for i in range(1,steps+1):
        t=i/steps
        p=tuple(old[j]+(new[j]-old[j])*t for j in range(3))
        d=terrain_depth(world,p)
        if d is not None and d>.20:return True
    return False


def vehicle_decision(server, entity, new):
    from vehicle_safety import _static_collision, _construction_collision
    old=tuple(entity.position)
    if not all(math.isfinite(v) for v in (*old,*new)) or math.dist(old,new)>60.:
        return old,'invalid-motion'
    if vehicle_terrain_cross(server,old,new):
        old_depth=terrain_depth(server.world,old)
        if old_depth is not None and old_depth>.20:
            return (old[0],old[1]+old_depth+.18,old[2]),'terrain-recovery'
        return old,'terrain-sweep'
    if _static_collision(server,old,new) or _construction_collision(server,old,new):
        return old,'solid-sweep'
    # A downward displacement cannot skip a verified constructed floor.
    if new[1]<old[1]:
        top=vehicle_floor(server,entity,new[0],old[1],new[2])
        if new[1]<top-.12 and old[1]>=top-.12:
            return old,'floor-sweep'
    return new,None


def correct_vehicle(server,session,entity,pos,found,component,payload):
    import struct
    from wire import message,varuint,stable_hash,blob
    ns,rpc,arg,size=found
    if len(payload)!=size:return
    server.__dict__.setdefault('_vehicle_proto_by_id',{})[entity.net_id]=(ns,component)
    old=tuple(entity.position)
    if pos!=old:
        server.world.relocate_entity(entity,pos)
        for b in server.built:
            if b['id']==entity.net_id:b['pos']=tuple(pos);break
    session.position=tuple(pos)
    # Do not forward attacker/client controls or rotation in a rejected pose.
    yaw=math.radians(float(getattr(entity,'yaw',0.)))*.5
    rot=getattr(entity,'rot',None) or (0.,math.sin(yaw),0.,math.cos(yaw))
    body=struct.pack('<3f4f',*pos,*rot)+bytes(size-28)
    raw=message('Mirror.RpcMessage',varuint(entity.net_id)+bytes([component])+struct.pack('<H',stable_hash(f'System.Void {ns}VehicleManager::{rpc}({arg})')&65535)+blob(body))
    now=time.monotonic()
    last=getattr(session,'_physical_vehicle_correction',(-1,0.))
    if last[0]!=entity.net_id or now-last[1]>=.22 or old!=pos:
        session._physical_vehicle_correction=(entity.net_id,now)
        session.send(raw)
        if old!=pos:
            for s in list(server.sessions.values()):
                if s is not session and s.spawned and entity.net_id in s.visible:s.send(raw)


def record_wall_strike(session,now):
    hits=session.__dict__.setdefault('_physical_native_wall_strikes',[])
    hits[:]=[t for t in hits if now-t<=15.]
    if not hits or now-hits[-1]>=1.5:hits.append(now)
    if len(hits)>=2:session.ac_kick('wallhack')

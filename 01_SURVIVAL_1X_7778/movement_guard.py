"""Defensive server-owned vertical movement validation. No trust in client state 5/swim.

Proof is conditional on verified world height/support, not packet-local vertical speed.
Unknown map geometry or latency is NOT sufficient grounds for a kick.
"""
import math

SUPPORT_GAP = 0.82   # network position / Unity physics tolerance, metres


def _nearby_pieces(session, pos):
    world = getattr(getattr(session, 'server', None), 'world', None)
    if world is None or not hasattr(world, 'piece_cells') or not hasattr(world, 'entities'):
        return ()
    if hasattr(world, 'wall_cell'):
        cx, cz = world.wall_cell(pos)
    else:
        cx, cz = math.floor(pos[0]/8), math.floor(pos[2]/8)
    ids=set()
    for x in range(cx-1,cx+2):
        for z in range(cz-1,cz+2):
            ids.update(world.piece_cells.get((x,z), ()))
    result=[]
    for i in ids:
        obj=world.entities.get(i)
        if obj is not None and getattr(obj,'health',1)>0 and getattr(obj,'kind','piece')=='piece':
            if abs(obj.position[0]-pos[0])<5 and abs(obj.position[2]-pos[2])<5 and abs(obj.position[1]-pos[1])<8:
                result.append(obj)
    return result


def near_ladder(session,pos):
    # State 5 is merely a client claim, never evidence of an actual ladder.
    for obj in _nearby_pieces(session,pos):
        name=str(getattr(obj,'prefab','')).lower()
        if ('ladder' in name or 'stairs' in name or 'staircase' in name or 'ramp' in name):
            if abs(obj.position[0]-pos[0])<2.1 and abs(obj.position[2]-pos[2])<2.1 and abs(obj.position[1]-pos[1])<5.0:
                return True
    return False


def _supports(session,pos):
    """Return (support_known, ground_y, supported).

    Unknown native map platforms cause a *grace*, not a false flight kick.
    """
    world=getattr(session.server,'world',None)
    terrain=getattr(world,'terrain',None)
    try:
        ground=float(terrain.height(pos[0],pos[2]))
        if not math.isfinite(ground):return False,None,True
    except (AttributeError,ValueError,TypeError,IndexError):
        return False,None,True
    if -0.65 <= pos[1]-ground <= SUPPORT_GAP:
        return True,ground,True
    # Use verified horizontal faces of native static BoxColliders. A player
    # standing on a known elevated platform is not unsupported flight.
    from vehicle_safety import _static_support_height, TERRAIN_CLEARANCE
    try:
        top = _static_support_height(session.server, pos[0], pos[1]+TERRAIN_CLEARANCE, pos[2]) - TERRAIN_CLEARANCE
        if math.isfinite(top) and -0.15 <= pos[1]-top <= SUPPORT_GAP:
            return True,ground,True
    except (AttributeError, ValueError, TypeError, KeyError, IndexError, OSError):
        pass
    pieces=_nearby_pieces(session,pos)
    for obj in pieces:
        name=str(getattr(obj,'prefab','')).lower()
        # Being close to a scaffold, ramp or ladder is *ambiguous*, so skip
        # punitive flight checks. Do not use proximity to prove cheating.
        if any(k in name for k in ('ladder','stairs','staircase','ramp')):
            if abs(obj.position[0]-pos[0])<2 and abs(obj.position[2]-pos[2])<2:
                return True,ground,True
        if any(k in name for k in ('floor','foundation','roof','ceiling')):
            try:
                from construction_guard import local, native_geometry
                p=local(obj,pos)
                solids=native_geometry(obj.prefab)
                if solids:
                    for solid in solids:
                        lo=solid['min'] if solid['type']=='box' else solid['bounds']['min']
                        hi=solid['max'] if solid['type']=='box' else solid['bounds']['max']
                        if lo[0]-0.35<=p[0]<=hi[0]+0.35 and lo[2]-0.35<=p[2]<=hi[2]+0.35:
                            if -0.35<=p[1]-hi[1]<=SUPPORT_GAP:return True,ground,True
                else:
                    # Unknown roof prefab: uncertain map physics. Never kick
                    # for someone standing close to a plausible platform.
                    if abs(p[0])<1.9 and abs(p[2])<1.9 and -0.25<=p[1]<=3.7:
                        return True,ground,True
            except (ValueError,TypeError,IndexError,KeyError,AttributeError):
                return True,ground,True
    # Water only excuses flight at the real server water surface; do not trust
    # a forged swimming movement state by itself.
    for host in (world,terrain,session.server):
        level=getattr(host,'water_height',None)
        try:
            level=float(level(pos[0],pos[2]) if callable(level) else level)
            if math.isfinite(level) and pos[1]<=level+1.8:
                return True,ground,True
        except (TypeError,ValueError,AttributeError):
            pass
    # Conservative fallback for maps where sea level is near world 0 but not
    # exposed as a server attribute. This is a forgiveness zone, NOT a kick.
    if ground<0 and -3.0<=pos[1]<=3.0:
        return True,ground,True
    return True,ground,False


def _in_marked_radtown(session, pos):
    """Only server-owned map zoning, never client-declared location."""
    world = getattr(getattr(session, 'server', None), 'world', None)
    if world is None:
        return False
    try:
        for zone in getattr(world, 'zones', ()):
            if zone.get('kind') != 'radtown':
                continue
            x, z = zone['center']
            r = float(zone['radius'])
            if 3.0 <= r <= 150.0 and (pos[0]-x)**2 + (pos[2]-z)**2 <= (r+1.0)**2:
                return True
    except (TypeError, ValueError, KeyError, IndexError, OverflowError):
        return False
    return False


def _plausible_static_ladder(session, old, pos, now, dt, state):
    """Non-punitive handling of a *possible* static Nuclear Power Station ladder.

    APK scene has tall tower_ladder BoxColliders, but world-space placement is
    not currently in the server terrain cache. Do not claim a precise hitbox.
    Only accept a narrow, short-range, slow ascent within a server-owned radtown
    zone, in climbing state. Other anticheat (collision/teleport) still runs.
    """
    key = '_mg_static_ladder'
    record = session.__dict__.get(key)
    if (state != 5 or not 0.005 <= dt <= 0.60
            or not _in_marked_radtown(session, old)
            or not _in_marked_radtown(session, pos)):
        session.__dict__.pop(key, None)
        return False
    if not all(math.isfinite(v) for v in (*old, *pos, now, dt)):
        session.__dict__.pop(key, None)
        return False
    dy = pos[1] - old[1]
    horizontal = math.hypot(pos[0]-old[0], pos[2]-old[2])
    # Bounds include position quantization and ordinary packet jitter.
    # Unrealistically fast ascent / lateral movement is NOT whitelisted.
    if (dy < -0.55 or dy > 4.5 * dt + 0.35
            or horizontal > 2.8 * dt + 0.18
            or (dy < 0.015 and horizontal > 0.15)):
        session.__dict__.pop(key, None)
        return False
    if record is None:
        record = {'start': now, 'last': now, 'x': old[0], 'z': old[2],
                  'y': old[1], 'last_up': now if dy > 0.01 else -1e9,
                  'up_steps': 0, 'rise': 0.0, 'samples': [(now-dt, old[1])]}
        session.__dict__[key] = record
    if (now-record['last'] > 0.85 or now-record['start'] > 120.0
            or math.hypot(pos[0]-record['x'], pos[2]-record['z']) > 1.45
            or pos[1]-record['y'] > 20.5):
        session.__dict__.pop(key, None)
        return False
    # Use an actual one-second ascent window: rapid buffered packets cannot
    # bypass the speed ceiling by exploiting the per-packet tolerance.
    samples = record['samples']
    samples[:] = [(t, y) for t, y in samples if now-t <= 1.0]
    if samples:
        t0, y0 = samples[0]
        if pos[1]-y0 > 4.5 * max(0.0, now-t0) + 0.60:
            session.__dict__.pop(key, None)
            return False
    samples.append((now, pos[1]))
    record['last'] = now
    if dy > 0.01:
        record['last_up'] = now
        record['up_steps'] += 1
        record['rise'] += dy
    # Idle climbing state only remains tolerated after a measured real ascent;
    # simply sending state=5 while hovering never grants this concession.
    if now-record['last_up'] > 1.25 and (record['up_steps'] < 3 or record['rise'] < 0.45):
        return False
    return True


def check_flight(session,old,pos,now,dt,state,grace=False):
    """Return (kind, evidence) only for sustained unsupported motion.

    The caller owns strike accumulation, corrective rollback and kicking.
    """
    key='_mg_air_state'
    if grace or dt<=0 or dt>0.75 or getattr(session,'in_vehicle',False):
        session.__dict__.pop(key,None)
        session.__dict__.pop('_mg_static_ladder',None)
        return None
    if _plausible_static_ladder(session,old,pos,now,dt,state):
        session.__dict__.pop(key,None)
        # Do not carry prior ambiguous climb samples into a kick.
        session.__dict__.get('_mg_strikes',{}).pop('jumphack',None)
        return None
    try:
        known,ground,supported=_supports(session,pos)
    except Exception:
        # A broken geometry cache must not kick real players.
        session.__dict__.pop(key,None)
        return None
    if not known or supported or (state==5 and near_ladder(session,pos)):
        session.__dict__.pop(key,None)
        if known and supported:
            session.__dict__['_mg_last_supported_y']=pos[1]
            session.__dict__['_mg_last_supported_at']=now
        return None
    current=pos[1]-ground
    if current<2.7:
        session.__dict__.pop(key,None)
        return None
    air=session.__dict__.get(key)
    if air is None:
        supported_at=session.__dict__.get('_mg_last_supported_at',-1e9)
        start_y=session.__dict__.get('_mg_last_supported_y',old[1]) if now-supported_at<3.5 else old[1]
        air={'since':now, 'max_y':pos[1], 'min_y':pos[1], 'last_y':pos[1],
             'hover_since':now, 'start_y':start_y, 'anchor_y':old[1]}
        session.__dict__[key]=air
        return None
    air['max_y']=max(air['max_y'],pos[1]);air['min_y']=min(air['min_y'],pos[1])
    dy=pos[1]-old[1]
    # A normal ballistic jump has an apex and then descends. A jumphack
    # repeatedly gains altitude in one unsupported phase beyond game jumps.
    if dy < -0.18:
        air['hover_since']=now
        air['anchor_y']=pos[1]
    elapsed=now-air['since']
    ascent=air['max_y']-air['start_y']
    if (elapsed>=0.45 and ascent>4.6 and pos[1]>air['start_y']+3.9
            and dy>=-0.15 and elapsed<=5.0):
        session.__dict__.pop(key,None)
        return 'jumphack',f'unsupported ascent={ascent:.2f}m air={elapsed:.2f}s state={state}'
    # Hovering or moving sideways at a large unsupported altitude for many
    # seconds is evidence of fly, not ordinary dropping off a tall building.
    if abs(pos[1]-air['anchor_y'])>1.5:
        air['anchor_y']=pos[1];air['hover_since']=now
    if (elapsed>=5.5 and current>4.5 and now-air['hover_since']>=4.5):
        session.__dict__.pop(key,None)
        return 'flyhack',f'hover={now-air["hover_since"]:.1f}s height={current:.1f}m state={state}'
    air['last_y']=pos[1]
    return None

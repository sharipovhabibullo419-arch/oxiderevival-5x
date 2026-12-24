"""Server-owned wildlife and loot poses. Unity values from PACKE export.
No client-supplied coordinates are used. Terrain/support simulation is approximate.
"""
import math
import random
import time
from wire import message, varuint, string

# NavMeshAgent / AnimalVitals / Random Patrol assets in supplied export.
ANIMALS = {'bear': (400., 2.2), 'boar': (100., 1.5), 'deer': (200., 1.5)}
SPEED, ACCEL, TURN = 3.5, 8., 120.
VIEW_RADIUS, VIEW_ANGLE, PATROL_RADIUS = 15., 150., 10.


def name_payload(name):
    # NetworkName.OnSerialize calls get_name -> NetworkWriterExtensions.WriteString.
    # Component framing has a one-byte length; truncate on UTF-8 boundaries.
    name = str(name or '').replace('\x00', '')
    return string(name.encode('utf-8', errors='replace')[:240].decode('utf-8', errors='ignore'))


def nearby_pieces(world, pos):
    cx, cz = world.wall_cell(pos)
    for ix in range(cx-1, cx+2):
        for iz in range(cz-1, cz+2):
            for nid in world.piece_cells.get((ix, iz), ()):
                obj = world.entities.get(nid)
                if obj is not None and obj.health > 0:
                    yield obj


def support_height(server, x, y, z):
    from construction_guard import local, native_geometry, shape, _tri_hits
    world = server.world
    top = float(world.terrain.height(x, z))
    # Flat building surfaces: box tops or actual mesh triangle intersections.
    # Static map box support uses the verified atlas, not guessed building height.
    from vehicle_safety import _static_support_height, TERRAIN_CLEARANCE
    top = max(top, _static_support_height(server,x,y+TERRAIN_CLEARANCE,z)-TERRAIN_CLEARANCE)
    for obj in nearby_pieces(world, (x,y,z)):
        if shape(obj.prefab) not in ('foundation', 'floor'):
            continue
        p = local(obj, (x,y,z))
        if abs(obj.position[0]-x)>5 or abs(obj.position[2]-z)>5 or abs(obj.position[1]-y)>12:
            continue
        for solid in native_geometry(obj.prefab) or ():
            if solid.get('type') == 'box':
                lo,hi=solid['min'],solid['max']
                if lo[0]<=p[0]<=hi[0] and lo[2]<=p[2]<=hi[2]:
                    h=obj.position[1]+hi[1]*obj.scale
                    if h<=y+.20: top=max(top,h)
            elif solid.get('type') == 'mesh':
                lo,hi=solid['bounds']['min'],solid['bounds']['max']
                if lo[0]<=p[0]<=hi[0] and lo[2]<=p[2]<=hi[2]:
                    upper=min(hi[1]+.01,p[1]+.20/obj.scale)
                    lower=lo[1]-.01
                    if upper>lower:
                        hits=_tri_hits((p[0],upper,p[2]),(p[0],lower,p[2]),solid)
                        if hits:
                            h=obj.position[1]+(upper+(lower-upper)*hits[0])*obj.scale
                            top=max(top,h)
    return top


def blocked(server, a, b):
    from construction_guard import evidence, shape
    from combat_visibility import _native_hit
    from static_scene_guard import blocked as scene_blocked
    # Horizontal motion above the ground; vertical landings use support_height.
    for obj in nearby_pieces(server.world, a):
        kind = shape(obj.prefab)
        if kind not in ('wall','door','gate','aperture','high_wall'):
            continue
        if kind in ('door','gate') and server.doors.get(obj.net_id, False):
            continue
        native = _native_hit(obj, a, b)
        if native is True or (native is None and evidence(obj, a, b)):
            return True
    return scene_blocked(server, a, b)


def bag_step(server, pos, velocity, dt):
    x,y,z = pos
    vx,vy,vz = velocity
    ground = support_height(server,x,y,z)
    if y <= ground+.06 and vy <= 0:
        # Approximate downhill rolling from terrain gradient; no movement on
        # flat built platforms. Gravity uses Unity's default 9.81 m/s².
        h = server.world.terrain.height
        if ground > h(x,z)+.12:
            return (x,ground,z), (0.,0.,0.)
        gx, gz = (h(x+.5,z)-h(x-.5,z)), (h(x,z+.5)-h(x,z-.5))
        slope = math.hypot(gx,gz)
        if slope < .22:
            return (x,ground,z), (0.,0.,0.)
        ax, az = -gx*9.81/(1+slope*slope), -gz*9.81/(1+slope*slope)
        vx, vz = (vx+ax*dt)*.90, (vz+az*dt)*.90
        speed = math.hypot(vx,vz)
        if speed > 5.:
            vx,vz = vx*5/speed,vz*5/speed
        nx,nz = x+vx*dt,z+vz*dt
        if max(abs(nx),abs(nz)) > 1535:
            return (x,ground,z),(0.,0.,0.)
        ng = support_height(server,nx,ground,nz)
        if ng > ground+.18 or blocked(server,(x,ground+.18,z),(nx,max(ground,ng)+.18,nz)):
            return (x,ground,z),(0.,0.,0.)
        return (nx,max(ng,ground-.4),nz),(vx,0.,vz)
    vy = max(-30.,vy-9.81*dt)
    ny = max(ground,y+vy*dt)
    return (x,ny,z),(vx,0. if ny == ground else vy,vz)


def bag_tick(server, dt=.1):
    world = server.world
    if world is None or not server.backpacks:
        return
    now = time.monotonic()
    # Round robin across all bags; settled bags are rechecked after a second
    # so removing a floor also causes them to fall.
    ids = list(server.backpacks)
    cursor = server.__dict__.get('_bag_cursor',0) % len(ids)
    budget = min(48,len(ids))
    server._bag_cursor = (cursor+budget)%len(ids)
    for i in range(budget):
        nid = ids[(cursor+i)%len(ids)]
        info = server.backpacks.get(nid)
        ent = world.entities.get(nid)
        if not info or ent is None or not info['prefab'].lower().endswith('/backpack.prefab'):
            continue
        if now < info.get('_next_motion',0):
            continue
        old = tuple(ent.position)
        try:
            # Round-robin bags can miss ticks. Catch up with small substeps,
            # not a single large sweep that could tunnel through support.
            elapsed = min(.5,max(dt,now-info.get('_motion_at',now-dt)))
            info['_motion_at'] = now
            steps = max(1,math.ceil(elapsed/.1-1e-9))
            new,vel=old,info.get('_velocity',(0.,0.,0.))
            for _ in range(steps):
                new,vel=bag_step(server,new,vel,elapsed/steps)
        except (AttributeError, ValueError, TypeError, IndexError, KeyError, OSError):
            continue
        info['_velocity'] = vel
        moved = math.dist(old,new) > .0001
        info['_next_motion'] = now + (0. if moved or any(vel) else .35)
        if moved:
            crossed = world.relocate_entity(ent,new)
            info['pos'] = list(new)
            if crossed:
                world.refresh_near(old)
                world.refresh_near(new)
        # Client Rigidbody handles visual fall locally. No verified transform
        # RPC exists for this prefab: never send a second SpawnMessage here.
        # Server collision/loot position remains authoritative.


def angle_delta(target, yaw):
    return (target-yaw+180.)%360.-180.


def seen(pos, yaw, other):
    dx,dz = other[0]-pos[0],other[2]-pos[2]
    return (dx*dx+dz*dz <= VIEW_RADIUS**2 and abs(other[1]-pos[1]) < 4.
            and abs(angle_delta(math.degrees(math.atan2(dx,dz)),yaw)) <= VIEW_ANGLE/2)


def animal_goal(server, st, ent, players, now):
    pos = ent.position
    kind = st['kind']
    candidates = [p for p in players if not p.in_safe and seen(pos,ent.yaw,p.position)
                  and not blocked(server,(pos[0],pos[1]+.55,pos[2]),
                                  (p.position[0],p.position[1]+.55,p.position[2]))]
    target = st.get('target')
    if target not in players or (target is not None and (target.in_safe or math.dist(pos,target.position)>15.)):
        target = None
    if target is None and candidates:
        target = min(candidates,key=lambda p:math.dist(pos,p.position))
    st['target'] = target
    if target is not None:
        dx,dz = target.position[0]-pos[0],target.position[2]-pos[2]
        dist = math.hypot(dx,dz)
        if kind == 'deer':
            if dist < .01: return None,0.
            return (pos[0]-dx/dist*8,pos[2]-dz/dist*8),0.
        return (target.position[0],target.position[2]),ANIMALS.get(kind,(0,2.))[1]
    wp = st.get('_wander_to')
    if wp and math.hypot(wp[0]-pos[0],wp[1]-pos[2]) <= .35:
        st['_wander_to'] = None
        st['_wait_until'] = now+random.uniform(8.,15.)
        return None,0.
    if now < st.get('_wait_until',0):
        return None,0.
    if wp is None or now > st.get('_wander_until',0):
        home = st.setdefault('_patrol_origin',(pos[0],pos[2]))
        for _ in range(5):
            a,r = random.uniform(0,2*math.pi), random.uniform(2.,PATROL_RADIUS)
            x,z = home[0]+math.sin(a)*r,home[1]+math.cos(a)*r
            h = server.world.terrain.height(x,z)
            if h < 1. or abs(h-pos[1])>3. or server.world.in_zone(x,z):
                continue
            st['_wander_to'],st['_wander_until'] = (x,z),now+12.
            return (x,z),0.
        st['_wait_until'] = now+2.
        return None,0.
    return wp,0.


def animal_step(server, st, ent, goal, stop, dt):
    pos = ent.position
    if goal is None:
        st['_speed']=0.
        return pos
    dx,dz = goal[0]-pos[0],goal[1]-pos[2]
    distance = math.hypot(dx,dz)
    if distance <= max(stop,.02):
        st['_speed']=0.
        return pos
    desired = math.degrees(math.atan2(dx,dz))%360.
    avoid=st.get('_avoid_heading')
    if avoid is not None:
        desired=avoid
        if abs(angle_delta(desired,ent.yaw))<12.:
            st.pop('_avoid_heading',None)
    turn = angle_delta(desired,ent.yaw)
    ent.yaw = (ent.yaw+max(-TURN*dt,min(TURN*dt,turn)))%360.
    speed = min(SPEED,st.get('_speed',0.)+ACCEL*dt)
    st['_speed'] = speed
    if abs(turn)>65.:
        return pos
    step = min(speed*dt,distance-stop)
    rad = math.radians(ent.yaw)
    x,z = pos[0]+math.sin(rad)*step,pos[2]+math.cos(rad)*step
    y = server.world.terrain.height(x,z)
    if (max(abs(x),abs(z))>1535 or y<1. or abs(y-pos[1])>max(.35,step*1.2)
            or server.world.in_zone(x,z) or blocked(server,(pos[0],pos[1]+.55,pos[2]),(x,y+.55,z))):
        # Local steering toward a legal neighbouring heading; no teleport,
        # preserve the native yaw rate. This is not a baked Unity NavMesh.
        for offset in (45., -45., 90., -90.):
            yaw=(ent.yaw+offset)%360.
            rr=math.radians(yaw)
            nx,nz=pos[0]+math.sin(rr)*step,pos[2]+math.cos(rr)*step
            ny=server.world.terrain.height(nx,nz)
            if (max(abs(nx),abs(nz))<=1535 and ny>=1. and abs(ny-pos[1])<=max(.35,step*1.2)
                    and not server.world.in_zone(nx,nz)
                    and not blocked(server,(pos[0],pos[1]+.55,pos[2]),(nx,ny+.55,nz))):
                st['_avoid_heading']=yaw
                break
        st['_speed']=0.
        return pos
    return x,y,z

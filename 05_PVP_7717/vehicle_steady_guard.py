"""Copter correction limiter: server-authoritative without per-packet rubber-banding.

This does not replace Unity's local rigidbody controller. Collisions are checked
against the same verified world colliders used by the existing vehicle_safety.
"""
from __future__ import annotations
import math
import os
import time
from dataclasses import dataclass
from vehicle_safety import check_copter_move

# Only send one position correction per 220ms for repeated invalid client samples.
CORRECTION_PERIOD = 0.22
MIN_CORRECTION_DELTA = 0.055

@dataclass(frozen=True)
class Decision:
    blocked: bool
    position: tuple
    send: bool
    reason: str | None


def _valid(p):
    try:
        xyz = tuple(float(x) for x in p)
        return xyz if len(xyz) == 3 and all(math.isfinite(x) for x in xyz) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _ok(server, entity, pos):
    p, why = check_copter_move(server, entity, pos)
    # A terrain clamp means the requested altitude is not safe.
    return why is None and _valid(p) == pos


def decide(server, session, entity, requested, now=None):
    now = time.monotonic() if now is None else now
    new = _valid(requested)
    old = _valid(getattr(entity, 'position', None))
    if old is None or new is None:
        return Decision(True, old or (0., 0., 0.), False, 'invalid-vehicle-position')

    # The old collision code uses a fairly large generic pivot clearance (0.8m)
    # despite the copter prefab having no verified hull dimensions. Do not force
    # such vertical repositioning on EVERY client packet; it creates a feedback
    # loop between predicted client physics and server corrections.
    safe, reason = check_copter_move(server, entity, new)
    if reason == 'below-terrain':
        world = getattr(server, 'world', None)
        terrain = getattr(world, 'terrain', None)
        if terrain is not None:
            try:
                ground = float(terrain.height(new[0], new[2]))
                # Allow a small pivot difference near the ground. This is not a
                # hull sweep. Do not use it to bypass known static collisions.
                import vehicle_safety
                if new[1] >= ground + 0.18:
                    if not vehicle_safety._static_collision(server, old, new) and not vehicle_safety._construction_collision(server, old, new):
                        return Decision(False, new, False, None)
                else:
                    # Deep penetration is not accepted. Prefer the last valid
                    # server altitude over forcing the copter to +0.8m every
                    # frame (which fights the client's rotor controller).
                    if old[1] >= ground + 0.18:
                        safe = old
                    else:
                        safe = (new[0], ground + 0.28, new[2])
                        if vehicle_safety._static_collision(server, old, safe) or vehicle_safety._construction_collision(server, old, safe):
                            safe = old
                    reason = 'below-terrain'
            except (ValueError, TypeError, OverflowError, AttributeError):
                pass
    if reason is None:
        return Decision(False, new, False, None)

    # Do not allow the old code to continuously snap a moving copter back to
    # exactly the previous frame. A small amount of legal sideways motion is
    # much less jarring than a full teleport backward.
    safe = _valid(safe) or old
    if reason in ('static-box-collision', 'constructed-piece-collision', 'terrain-and-building'):
        candidates = ((new[0], old[1], old[2]),
                      (old[0], old[1], new[2]),
                      (old[0], new[1], old[2]))
        legal = []
        for candidate in candidates:
            if _ok(server, entity, candidate):
                legal.append(candidate)
        if legal:
            safe = min(legal, key=lambda p: math.dist(p, new))

    states = server.__dict__.setdefault('_revoked_copter_corrections', {})
    state = states.get(entity.net_id)
    if state is None or state[0] != id(entity):
        state = (id(entity), -1e6, None)
    _, last_time, last_safe = state
    error = math.dist(safe, new)
    # Some clients oscillate by a few cm while hovering; don't send a stream
    # of opposing forces for precision noise.
    should_send = (error >= MIN_CORRECTION_DELTA and now - last_time >= CORRECTION_PERIOD)
    if should_send:
        states[entity.net_id] = (id(entity), now, safe)
    if len(states) > 2048:
        for key in list(states)[:1024]:
            states.pop(key, None)
    return Decision(True, safe, should_send, reason)


def apply_correction(server, session, entity, pos, found, component, payload, send_to_pilot=True):
    """Send corrected *client-native* HeliMove, preserving its control channels.

    The previous server helper replaced the last four floats with zeros. That
    resets controls on every correction and can create a downward lurch.
    """
    import struct
    from wire import stable_hash, message, varuint, blob
    ns, rpc, arg, size = found
    if size != 44 or len(payload) != 44:
        return False
    old = tuple(entity.position)
    if pos != old:
        world = server.world
        oc, nc = world.cell(old), world.cell(pos)
        entity.position = tuple(pos)
        if oc != nc:
            world.cells.get(oc, set()).discard(entity.net_id)
            world.cells.setdefault(nc, set()).add(entity.net_id)
        for b in server.built:
            if b['id'] == entity.net_id:
                b['pos'] = tuple(pos)
                break
    session.position = tuple(pos)
    server.vehicle_proto = (ns, component)
    body = struct.pack('<3f', *pos) + payload[12:]
    raw = message('Mirror.RpcMessage', varuint(entity.net_id) + bytes([component])
                  + struct.pack('<H', stable_hash(f'System.Void {ns}VehicleManager::{rpc}({arg})') & 0xffff)
                  + blob(body))
    for recipient in list(server.sessions.values()):
        if (recipient.spawned and entity.net_id in recipient.visible and not recipient.writer.is_closing()
                and (send_to_pilot or recipient is not session)):
            recipient.send(raw)
    return True

# -*- coding: utf-8 -*-
"""Server-authoritative wildlife behaviour: roaming, chasing and melee attacks.

The animal prefabs have no NetworkTransform, so a pose change is replicated by
re-creating the visual replica at the new pose (ObjectDestroyMessage + SpawnMessage
with the same netId). Client-side AI is never used.
"""
from __future__ import annotations

import logging
import math
import time

from wire import message, varuint

LOG = logging.getLogger(__name__)

ANIMALS = {
    'bear': {'walk': 1.9, 'run': 6.0, 'damage': 30.0, 'aggro': 26.0, 'chase': True},
    'boar': {'walk': 2.1, 'run': 6.8, 'damage': 20.0, 'aggro': 30.0, 'chase': True},
    'deer': {'walk': 2.4, 'run': 7.6, 'damage': 0.0, 'aggro': 0.0, 'chase': False},
}
DEFAULT = {'walk': 2.0, 'run': 6.0, 'damage': 0.0, 'aggro': 0.0, 'chase': False}

ATTACK_RADIUS = 2.9
ATTACK_COOLDOWN = 1.25
AI_BUDGET = 12
POSE_INTERVAL = 0.6
POSE_EPSILON = 0.30
ATTACK_ANIM = 'Attack'


def _settings(kind):
    key = str(kind or '').lower()
    base = dict(ANIMALS.get(key, DEFAULT))
    try:
        import config
        override = getattr(config, 'ANIMAL_DAMAGE', None)
        if isinstance(override, dict) and key in override:
            base['damage'] = float(override[key])
    except Exception:
        pass
    return base


def _alive_players(server):
    out = []
    for session in tuple(server.sessions.values()):
        if getattr(session, 'spawned', False) and not getattr(session, 'dead', False) \
                and not getattr(session, 'respawning', False):
            out.append(session)
    return out


def _nearest(players, position):
    best, best_d2 = None, None
    for session in players:
        pos = getattr(session, 'position', None)
        if not pos:
            continue
        d2 = (pos[0] - position[0]) ** 2 + (pos[1] - position[1]) ** 2 + (pos[2] - position[2]) ** 2
        if best_d2 is None or d2 < best_d2:
            best, best_d2 = session, d2
    return best, (math.sqrt(best_d2) if best_d2 is not None else float('inf'))


def _attack(server, net_id, state, entity, settings, now):
    target = state.get('target')
    if target is None or settings['damage'] <= 0:
        return
    if getattr(target, 'dead', False) or getattr(target, 'in_safe', False):
        return
    pos = getattr(target, 'position', None)
    if not pos:
        return
    distance = math.dist(tuple(entity.position), tuple(pos))
    if distance > ATTACK_RADIUS:
        return
    if now - float(state.get('last_atk') or 0.0) < ATTACK_COOLDOWN:
        return
    state['last_atk'] = now
    kind = state['kind']
    try:
        target.take_damage(settings['damage'], kind, killer=kind, weapon=kind, distance=distance)
        LOG.info('ANIMAL ATTACK kind=%s netId=%s target=%s damage=%.0f dist=%.1f',
                 kind, net_id, getattr(target, 'net_id', '?'), settings['damage'], distance)
    except Exception:
        LOG.exception('ANIMAL ATTACK failed netId=%s', net_id)
    try:
        from wire import string
        raw = server._animal_rpc(net_id, 'AIBrain',
                                 'System.Void Oxide.AI.AIBrain::RpcAnimToggleBool(System.String,System.Boolean)',
                                 string(ATTACK_ANIM) + b'\x01')
        if raw is not None:
            for session in _alive_players(server):
                if net_id in getattr(session, 'visible', ()):
                    session.send(raw)
    except Exception:
        LOG.debug('ANIMAL ATTACK anim unavailable netId=%s', net_id)


def _replicate(server, world, net_id, entity, state, now, moving):
    destroy = message('Mirror.ObjectDestroyMessage', varuint(net_id))
    try:
        spawn = world.spawn_message(entity)
    except Exception:
        LOG.exception('ANIMAL spawn_message failed netId=%s', net_id)
        return 0
    pose = (tuple(round(c, 2) for c in entity.position), round(float(entity.yaw), 1))
    sent_count = 0
    for session in tuple(server.sessions.values()):
        if not getattr(session, 'spawned', False) or net_id not in getattr(session, 'visible', ()):
            continue
        book = session.__dict__.setdefault('_animal_motion_sent', {})
        last = book.get(net_id)
        if last is not None:
            last_pose, last_at = last[1], last[0]
            if now - last_at < POSE_INTERVAL:
                continue
            if math.dist(tuple(entity.position), tuple(last_pose)) < POSE_EPSILON \
                    and abs(float(entity.yaw) - float(last[1][2])) < 5.0:
                continue
        book[net_id] = (now, pose[0] + (pose[1],))
        try:
            session.send(destroy, spawn)
            sent_count += 1
        except Exception:
            LOG.debug('ANIMAL replica send failed netId=%s', net_id)
    if moving and state.get('_anim_moving') is not True:
        state['_anim_moving'] = True
        try:
            server.animal_anim(net_id, True)
        except Exception:
            pass
    elif not moving and state.get('_anim_moving') is True:
        state['_anim_moving'] = False
        try:
            server.animal_anim(net_id, False)
        except Exception:
            pass
    return sent_count


def tick(server, dt=0.1):
    import world_motion as motion

    world = getattr(server, 'world', None)
    animals = getattr(server, 'animals', None)
    if world is None or not animals:
        return 0
    players = _alive_players(server)
    if not players:
        return 0
    now = time.monotonic()
    activity = float(getattr(__import__('config'), 'ANIMAL_ACTIVITY_RADIUS', 85.0))

    ids = list(animals)
    cursor = server.__dict__.get('_animal_ai_cursor', 0)
    if ids:
        cursor %= len(ids)
    scheduled = [ids[(cursor + i) % len(ids)] for i in range(min(len(ids), AI_BUDGET))] if ids else []
    server._animal_ai_cursor = (cursor + AI_BUDGET) % len(ids) if ids else 0

    moved_any = 0
    for net_id in scheduled:
        state = animals.get(net_id)
        entity = world.entities.get(net_id)
        if state is None or entity is None or getattr(entity, 'health', 1) <= 0:
            continue
        settings = _settings(state.get('kind'))
        near, distance = _nearest(players, tuple(entity.position))
        if near is None or distance > activity:
            state['_speed'] = 0.0
            state['_moving'] = False
            continue
        if not settings['chase'] or distance > settings['aggro']:
            state['target'] = None
        try:
            goal, stop = motion.animal_goal(server, state, entity, players, now)
        except Exception:
            LOG.exception('ANIMAL goal failed netId=%s', net_id)
            continue
        old = tuple(entity.position)
        motion.SPEED = settings['run'] if state.get('target') is not None else settings['walk']
        try:
            new = motion.animal_step(server, state, entity, goal, stop, dt)
        except Exception:
            LOG.exception('ANIMAL step failed netId=%s', net_id)
            continue
        state['pos'] = tuple(new)
        if math.dist(old, new) > 0.02:
            try:
                world.relocate_entity(entity, new)
            except Exception:
                LOG.exception('ANIMAL relocate failed netId=%s', net_id)
                continue
            state['_moving'] = True
            moved_any += 1
            _replicate(server, world, net_id, entity, state, now, True)
        else:
            state['_moving'] = False
        _attack(server, net_id, state, entity, settings, now)
        state['_processed_at'] = now
    return moved_any

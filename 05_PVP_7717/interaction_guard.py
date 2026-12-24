"""Shared authoritative reach checks for in-game object interactions."""
import math
from loot_visibility import blocked_by_building


def access(session, target, reach):
    if not session.can_act():
        return 'dead'
    server = session.server
    world = getattr(server, 'world', None)
    entity = world.entities.get(target) if world is not None else None
    if entity is None:
        return 'gone'
    try:
        a, b = tuple(session.position), tuple(entity.position)
        if len(a) != 3 or len(b) != 3 or not all(math.isfinite(x) for x in a+b):
            return 'invalid'
        if math.dist(a, b) > reach:
            return 'far'
    except (TypeError, ValueError, OverflowError):
        return 'invalid'
    if blocked_by_building(server, a, b, target, max_distance=reach+2.0):
        return 'wall'
    return None


def locked(session, target):
    lock = getattr(session.server, 'locks', {}).get(target)
    if not lock or not lock.get('locked'):
        return False
    account = getattr(session, 'account', None)
    return account is None or (account != lock.get('owner') and account not in lock.get('auth', ()))

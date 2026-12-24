"""Continuous rocket-vs-world segment collision using verified Unity world boxes.

Only scene solids with verified world Transform and matching terrain are tested.
Dynamic construction and terrain are handled by the existing combat simulator.
"""
from __future__ import annotations
import math
from static_scene_guard import blocked


def correct_rocket_impact(session, impact, flight_time):
    path = list(getattr(session, '_flight_path', ()) or ())
    if not path:
        return impact, flight_time, False
    try:
        pts = [tuple(map(float, p)) for p in path]
        end = tuple(map(float, impact))
        if len(end) != 3 or any(len(p) != 3 for p in pts):
            return impact, flight_time, False
        if not all(math.isfinite(v) for p in pts + [end] for v in p):
            return impact, flight_time, False
    except (ValueError, TypeError, OverflowError):
        return impact, flight_time, False
    if math.dist(pts[-1], end) > 1.e-6:
        pts.append(end)
    segments = [(a, b, math.dist(a, b)) for a, b in zip(pts, pts[1:])]
    total = sum(d for _, _, d in segments)
    if total < 1.e-6:
        return impact, flight_time, False
    travelled = 0.
    for i, (a, b, length) in enumerate(segments):
        if length < 1.e-6:
            continue
        # Preserve the original near-muzzle arming grace.
        arm = 0.2
        if travelled + length <= arm:
            travelled += length
            continue
        first_t = max(0., (arm - travelled) / length)
        first = tuple(a[j] + (b[j]-a[j])*first_t for j in range(3))
        if not blocked(session.server, first, b):
            travelled += length
            continue
        lo, hi = first_t, 1.
        for _ in range(16):
            mid = (lo+hi)*0.5
            test = tuple(a[j]+(b[j]-a[j])*mid for j in range(3))
            if blocked(session.server, first, test):
                hi = mid
            else:
                lo = mid
        surface = tuple(a[j]+(b[j]-a[j])*lo for j in range(3))
        ratio = min(1., max(0.001, (travelled+length*lo)/total))
        session._flight_hit = None  # no damage to a target behind the solid
        session._flight_end = 'solid'
        session._flight_surface = surface
        session._flight_path = pts[:i+1] + [surface]
        return surface, max(0.001, float(flight_time)*ratio), True
    return impact, flight_time, False

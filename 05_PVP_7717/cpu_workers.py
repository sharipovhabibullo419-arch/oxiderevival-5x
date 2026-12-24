"""Independent CPU jobs for REVOKED: never touch mutable game/Network state here.

On Python 3.14 free-threaded (GIL disabled): up to eight real CPU threads.
On regular CPython on Linux: up to eight separate worker processes.
Asyncio owns sessions, entities, inventory and packet ordering.
"""
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import math
import multiprocessing
import os
import sys
import threading


def free_threaded_python():
    checker = getattr(sys, '_is_gil_enabled', None)
    if checker is None:
        return False
    try:
        return not checker()
    except (RuntimeError, TypeError):
        return False


def background_affinity():
    raw=os.environ.get('REVOKED_CPU_BACKGROUND','')
    if not raw or not hasattr(os,'sched_setaffinity'):
        return
    try:
        os.sched_setaffinity(0,{int(v) for v in raw.split(',')})
    except (OSError,ValueError):
        # A restricted cpuset or a removed CPU must not kill a worker.
        pass


def cpu_worker_setup():
    """Background CPU jobs yield scheduling preference to latency-sensitive loops."""
    background_affinity()
    if not sys.platform.startswith('linux') or not hasattr(os, 'setpriority'):
        return
    try:
        # Linux nice is per thread; for a process-pool worker it applies to
        # that worker process. Do not lower priority of the main or I/O thread.
        current = os.getpriority(os.PRIO_PROCESS, 0)
        if current < 3:
            os.setpriority(os.PRIO_PROCESS, 0, 3)
    except (OSError, AttributeError):
        pass


def available_cpu_count():
    # Respect systemd CPUAffinity and container cgroup affinity.
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError, ValueError):
        return max(1, os.cpu_count() or 1)


def create_cpu_pool(workers=8):
    workers = max(1, min(8, available_cpu_count(), int(workers)))
    if free_threaded_python():
        return ThreadPoolExecutor(max_workers=workers, thread_name_prefix='cpu-nogil', initializer=cpu_worker_setup)
    # Android/Pydroid often lack a safely importable main module.
    if sys.platform == 'android' or 'pydroid' in sys.executable.lower():
        return ThreadPoolExecutor(max_workers=workers, thread_name_prefix='cpu-android')
    # Under a normal `python server.py` invocation __main__.__spec__ is None!
    # That must not force GIL-bound threads: server.py has a __main__ guard.
    return ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context('spawn'), initializer=cpu_worker_setup)


def cpu_worker_identity(_):
    return (os.getpid(), threading.get_ident())


def cpu_worker_warmup(_):
    # Hold each independent startup job briefly so the executor actually spins
    # up its worker slots. No game state or external I/O is touched here.
    import time
    time.sleep(0.12)
    return cpu_worker_identity(_)


def animal_despawn_batch(payload):
    animals, players, max_dist_sq = payload
    result = []
    for nid, pos in animals:
        ax, ay, az = pos
        if not players or all((ax-x)**2+(ay-y)**2+(az-z)**2 > max_dist_sq for x,y,z in players):
            result.append(nid)
    return result


def visibility_batch(payload):
    import heapq
    entities, requests = payload
    grid = {}
    for nid, important, x, z in entities:
        grid.setdefault((math.floor(x / 100), math.floor(z / 100)), []).append((nid, important, x, z))
    results = []
    for session_id, px, pz, r_imp, r_res, limit in requests:
        a, b = [], []
        r2i, r2r = r_imp*r_imp, r_res*r_res
        reach = int(math.ceil(max(r_imp, r_res) / 100.0))
        cx, cz = math.floor(px / 100), math.floor(pz / 100)
        for gx in range(cx-reach, cx+reach+1):
            for gz in range(cz-reach, cz+reach+1):
                for nid, important, x, z in grid.get((gx, gz), ()):
                    d2 = (x-px)**2 + (z-pz)**2
                    if important:
                        if d2 < r2i:
                            a.append((d2, nid))
                    elif d2 < r2r:
                        b.append((d2, nid))
        if len(b) > limit:
            b = heapq.nsmallest(limit, b)
        results.append((session_id, a+b))
    return results

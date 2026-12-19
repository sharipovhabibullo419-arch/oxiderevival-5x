"""Shared host-wide CPU budget; the Linux scheduler balances all five services."""
import os
MODES = ('survival_1x', 'survival_3x', 'fun_clean', 'fun_hvh', 'pvp')


def plan(cpus, mode):
    # Respect inherited cgroup/affinity permissions, including noncontiguous IDs.
    ids = tuple(sorted(set(cpus)))[:8]
    if mode not in MODES or not ids:
        return None
    return ids


def configure(mode):
    # Clear obsolete derived values: they must not re-pin a worker after upgrade.
    os.environ.pop('REVOKED_CPU_MAIN', None)
    os.environ.pop('REVOKED_CPU_BACKGROUND', None)
    if os.environ.get('REVOKED_CPU_LAYOUT', '8') == 'off' or not hasattr(os, 'sched_getaffinity'):
        return
    try:
        ids = plan(os.sched_getaffinity(0), mode)
        if ids is None:
            return
        os.sched_setaffinity(0, set(ids))
    except OSError:
        print('CPU layout: affinity unavailable; inherited scheduler mask', flush=True)
        return
    # Both the main asyncio thread and all background threads/processes may
    # run on any permitted CPU. Never expand the inherited service mask.
    os.environ['REVOKED_CPU_BACKGROUND'] = ','.join(map(str, ids))
    # Identical per-service defaults; no hard partition or guaranteed equal usage.
    # Keep pools small to avoid oversubscribing a host running five services.
    os.environ.setdefault('REVOKED_CPU_WORKERS', '2' if len(ids) >= 8 else '1')
    os.environ.setdefault('REVOKED_IO_WORKERS', '2')
    print('CPU layout: shared=%s compute_workers=%s io_workers=%s mode=%s' %
          (os.environ['REVOKED_CPU_BACKGROUND'], os.environ['REVOKED_CPU_WORKERS'],
           os.environ['REVOKED_IO_WORKERS'], mode), flush=True)

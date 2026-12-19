"""Private server-written last-played timestamps; no client-supplied account or time."""
import asyncio
import logging
import os
import time
from collections import OrderedDict

LOG = logging.getLogger(__name__)
MODES = frozenset(('survival_1x','survival_3x','fun_clean','fun_hvh','pvp'))

async def publish(server, account, mode, stamp):
    result = await server._pf_run(server._playfab_admin_call,
        'Server/UpdateUserReadOnlyData', {'PlayFabId': account,
        'Data': {'revoked_last_'+mode: str(stamp)}, 'Permission':'Private'})
    if not isinstance(result, dict) or result.get('code') != 200:
        raise RuntimeError('PlayFab history update failed')

def enqueue(server, session):
    mode = os.environ.get('REVOKED_SERVER_ID', '')
    account = getattr(session, '_verified_playfab_account', None)
    if (mode not in MODES or not isinstance(account, str) or not account
            or account != getattr(session,'account',None)
            or not getattr(session,'initialized',False)
            or not getattr(session,'spawned',False)
            or getattr(session,'_private_gate',False) or getattr(session,'kicked',False)
            or getattr(session,'is_test_bot',False)):
        return False
    pending = server.__dict__.setdefault('_history_pending',set())
    recent = server.__dict__.setdefault('_history_recent',OrderedDict())
    now = time.monotonic()
    if account in pending or len(pending) >= 64 or now-recent.get(account, -1e9) < 60:
        return False
    pending.add(account)
    async def worker():
        try:
            await publish(server, account, mode, int(time.time()))
            recent[account] = time.monotonic()
            recent.move_to_end(account)
            while len(recent)>4096:
                recent.popitem(last=False)
        except Exception:
            LOG.warning('PLAYFAB: last-played update unavailable')
        finally:
            pending.discard(account)
    asyncio.get_running_loop().create_task(worker(), name='last-played')
    return True

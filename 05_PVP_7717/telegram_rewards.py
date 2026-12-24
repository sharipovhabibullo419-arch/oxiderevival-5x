"""Account snapshots and reliable recurring Telegram case grants.

Case credits live in SQLite, so offline players receive them after linking.
"""
import asyncio
import json
import logging
from pathlib import Path

LOG = logging.getLogger('telegram.rewards')
BASE = Path(__file__).resolve().parent


def known_game_accounts(server):
    accounts = set()
    for session in tuple(getattr(server, 'sessions', {}).values()):
        aid = getattr(session, 'account', None)
        if aid and not str(aid).startswith('testbot:'):
            accounts.add(str(aid))
    accounts.update(str(aid) for aid in getattr(server, 'names', {}) if aid)
    for name in ('identities.json', 'players.json'):
        try:
            data = json.loads((BASE / name).read_text(encoding='utf-8'))
            if isinstance(data, dict):
                accounts.update(str(a) for a in data if a)
        except (OSError, ValueError, TypeError):
            LOG.debug('No account history in %s', name)
    return {a for a in accounts if 1 <= len(a) <= 128 and not a.startswith('testbot:')}


async def automatic_cases_loop(server):
    while True:
        try:
            store = getattr(server, 'tg_store', None)
            if store is not None and store.case_automation_status()['interval_seconds']:
                accounts = known_game_accounts(server)
                result = await asyncio.to_thread(store.run_due_auto_cases, accounts)
                if result:
                    LOG.info('CASE AUTO credited=%s accounts=%s amount=%s source=%s',
                             result['credited'], result['accounts'], result['amount'], result['source'])
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception('Auto case batch failed')
        await asyncio.sleep(60)
